"""A failed model call on a local runtime gets another attempt."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from bog_agents_cli import agent as agent_module
from bog_agents_cli.agent import (
    _is_local_model,
    _sandboxed_working_dir_section,
    get_system_prompt,
)

if TYPE_CHECKING:
    from pathlib import Path


def _build(tmp_path: Path, model: Any = None) -> Any:  # noqa: ANN401 - a fake chat model / compiled graph
    from bog_agents.token_audit import RecordingChatModel

    from bog_agents_cli.agent import create_cli_agent

    return create_cli_agent(
        model=model or RecordingChatModel(),
        assistant_id="agent",
        auto_approve=True,
        cwd=tmp_path,
    )


def _has_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> bool:
    from bog_agents import graph as graph_module

    names: list[str] = []
    original = graph_module._validate_middleware_ordering

    def _spy(middleware_list: list[Any]) -> None:
        names.extend(type(m).__name__ for m in middleware_list)
        return original(middleware_list)

    monkeypatch.setattr(graph_module, "_validate_middleware_ordering", _spy)
    _build(tmp_path)
    return "ProviderRetryMiddleware" in names


class TestLocalModelRetry:
    @pytest.mark.parametrize("provider", ["ollama", "local", "Ollama"])
    def test_a_local_provider_gets_a_second_attempt(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str
    ) -> None:
        monkeypatch.setattr(agent_module.settings, "model_provider", provider)

        assert _has_retry(tmp_path, monkeypatch) is True

    @pytest.mark.parametrize("provider", ["anthropic", "openai", None])
    def test_a_hosted_provider_is_left_as_it_was(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str | None
    ) -> None:
        monkeypatch.setattr(agent_module.settings, "model_provider", provider)

        assert _has_retry(tmp_path, monkeypatch) is False

    def test_an_ollama_model_is_recognised_by_its_class(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(agent_module.settings, "model_provider", None)
        ChatOllama = type("ChatOllama", (), {})  # noqa: N806 - stands in for the langchain class of that name

        assert _is_local_model(ChatOllama()) is True
        assert _is_local_model(object()) is False

    async def test_a_malformed_tool_call_from_the_runtime_is_tried_again(self) -> None:
        from bog_agents.middleware.provider_retry import ProviderRetryMiddleware

        class ResponseError(Exception):
            """Shaped like `ollama.ResponseError`: the server's text and its HTTP status."""

            status_code = 500

        calls: list[int] = []

        async def _model(_request: object) -> str:
            calls.append(1)
            if len(calls) == 1:
                msg = "error parsing tool call: raw='Let me look.{\"path\":\"/\"}', err=invalid character 'L'"
                raise ResponseError(msg)
            return "reply"

        middleware = ProviderRetryMiddleware(
            max_attempts=3, initial_delay_s=0, max_delay_s=0
        )

        assert await middleware.awrap_model_call(object(), _model) == "reply"  # type: ignore[arg-type]
        assert len(calls) == 2

    async def test_a_request_the_runtime_rejects_is_not_tried_again(self) -> None:
        from bog_agents.middleware.provider_retry import ProviderRetryMiddleware

        class ResponseError(Exception):
            status_code = 400

        calls: list[int] = []

        async def _model(_request: object) -> str:
            calls.append(1)
            msg = "registry.ollama.ai/library/x does not support tools"
            raise ResponseError(msg)

        middleware = ProviderRetryMiddleware(
            max_attempts=3, initial_delay_s=0, max_delay_s=0
        )

        with pytest.raises(ResponseError):
            await middleware.awrap_model_call(object(), _model)  # type: ignore[arg-type]
        assert len(calls) == 1


def _stop_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The checks carried by the built agent's stop gate (empty when there is none)."""
    from bog_agents import graph as graph_module
    from bog_agents.middleware.stop_gate import StopGateMiddleware

    gates: list[Any] = []
    original = graph_module._validate_middleware_ordering

    def _spy(middleware_list: list[Any]) -> None:
        gates.extend(m for m in middleware_list if isinstance(m, StopGateMiddleware))
        return original(middleware_list)

    monkeypatch.setattr(graph_module, "_validate_middleware_ordering", _spy)
    _build(tmp_path)
    assert len(gates) <= 1
    return list(gates[0]._checks) if gates else []


class TestEmptyReplyGate:
    def test_a_local_model_is_asked_again_after_an_empty_reply(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bog_agents.middleware.stop_gate import empty_reply_stop_check

        monkeypatch.setattr(agent_module.settings, "model_provider", "ollama")
        monkeypatch.delenv("BOG_AGENTS_STOP_GATE_CHECKS", raising=False)

        assert _stop_checks(tmp_path, monkeypatch) == [empty_reply_stop_check]

    def test_a_hosted_model_gets_no_gate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(agent_module.settings, "model_provider", "anthropic")
        monkeypatch.delenv("BOG_AGENTS_STOP_GATE_CHECKS", raising=False)

        assert _stop_checks(tmp_path, monkeypatch) == []

    def test_configured_command_checks_share_the_one_gate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bog_agents.middleware.stop_gate import empty_reply_stop_check

        monkeypatch.setattr(agent_module.settings, "model_provider", "ollama")
        monkeypatch.setenv("BOG_AGENTS_STOP_GATE_CHECKS", "true; echo ok")

        checks = _stop_checks(tmp_path, monkeypatch)

        assert checks[0] is empty_reply_stop_check
        assert len(checks) == 3


def _assembled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str | None = "ollama"
) -> tuple[list[str], list[Any]]:
    """Middleware class names (outermost first) and every tool bound to a real session on `provider`."""
    from bog_agents import graph as graph_module

    seen: dict[str, Any] = {}
    original = graph_module._langchain_create_agent

    def _spy(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 - forwards langchain's own signature
        middleware = list(kwargs.get("middleware") or [])
        seen["names"] = [type(m).__name__ for m in middleware]
        seen["tools"] = [
            *(kwargs.get("tools") or []),
            *(t for m in middleware for t in (getattr(m, "tools", None) or [])),
        ]
        return original(*args, **kwargs)

    monkeypatch.setattr(agent_module.settings, "model_provider", provider)
    monkeypatch.setattr(graph_module, "_langchain_create_agent", _spy)
    _build(tmp_path)
    return seen["names"], seen["tools"]


class TestUnparsedToolCallRecovery:
    def test_recovery_sits_outside_the_retry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        names, _ = _assembled(tmp_path, monkeypatch)

        assert names.index("ToolCallParserMiddleware") < names.index(
            "ProviderRetryMiddleware"
        )

    @pytest.mark.parametrize(
        ("raw", "tool_name"),
        [
            (
                'Search for it.{"path":"", "glob":"**/*.py","pattern":"FAILED","output_mode":"content"}',
                "grep",
            ),
            ('Run it.{"command": "python noisy.py"}', "execute"),
        ],
    )
    def test_a_call_only_one_session_tool_accepts_is_recovered(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str, tool_name: str
    ) -> None:
        from bog_agents.middleware.tool_call_parser import salvage_unparsed_tool_call

        _, tools = _assembled(tmp_path, monkeypatch)
        message = salvage_unparsed_tool_call(raw, tools)

        assert message is not None
        assert [call["name"] for call in message.tool_calls] == [tool_name]

    @pytest.mark.parametrize(
        "raw",
        [
            'Read it.{"file_path": "/src/app.py"}',  # also fits `delete`
            'List it.{"path": "/large_tool_results"}',  # also fits two git tools
        ],
    )
    def test_a_call_several_session_tools_accept_is_never_guessed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str
    ) -> None:
        from bog_agents.middleware.tool_call_parser import salvage_unparsed_tool_call

        _, tools = _assembled(tmp_path, monkeypatch)

        assert salvage_unparsed_tool_call(raw, tools) is None


class TestToolCallParserOnLocalRuntimes:
    @pytest.mark.parametrize("provider", ["ollama", "local", "Ollama"])
    def test_a_local_runtime_gets_the_parser_outside_the_retry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str
    ) -> None:
        names, _ = _assembled(tmp_path, monkeypatch, provider)

        assert names.count("ToolCallParserMiddleware") == 1
        assert names.index("ToolCallParserMiddleware") < names.index(
            "ProviderRetryMiddleware"
        )

    def test_a_provider_block_marked_openai_compatible_gets_it_too(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bog_agents_cli import local_provider

        monkeypatch.setattr(
            local_provider,
            "is_openai_compatible",
            lambda provider: provider == "lmstudio",
        )

        names, _ = _assembled(tmp_path, monkeypatch, "lmstudio")

        assert "ToolCallParserMiddleware" in names

    @pytest.mark.parametrize("provider", ["anthropic", "openai", None])
    def test_a_hosted_provider_does_not(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str | None
    ) -> None:
        names, _ = _assembled(tmp_path, monkeypatch, provider)

        assert "ToolCallParserMiddleware" not in names

    def test_text_form_tool_calls_from_an_openai_compatible_server_are_recovered(
        self,
    ) -> None:
        """What a server without a tool-call template returns: the call as plain content."""
        from bog_agents.middleware.tool_call_parser import parse_tool_calls_from_text

        content = '<tool_call>\n{"name": "read_file", "arguments": {"file_path": "/a.py"}}\n</tool_call>'

        calls, residual = parse_tool_calls_from_text(content)

        assert [(call["name"], call["args"]) for call in calls] == [
            ("read_file", {"file_path": "/a.py"})
        ]
        assert residual.strip() == ""

    def test_the_runtimes_parse_error_is_read_through_the_openai_client(self) -> None:
        """The `local` provider talks through the OpenAI client, which rewords the error."""
        import httpx
        import openai
        from bog_agents.middleware.tool_call_parser import unparsed_tool_call_text

        wrote = 'I\'ll search.\n{"pattern":"FAILED","output_mode":"content"}'
        body = {
            "error": {
                "message": f"error parsing tool call: raw='{wrote}', err=invalid character 'I' looking for beginning of value",
                "type": "api_error",
            }
        }
        transport = httpx.MockTransport(lambda _request: httpx.Response(500, json=body))
        client = openai.OpenAI(
            base_url="http://local.test/v1",
            api_key="unused",
            http_client=httpx.Client(transport=transport),
            max_retries=0,
        )

        with pytest.raises(openai.InternalServerError) as caught:
            client.chat.completions.create(
                model="m", messages=[{"role": "user", "content": "hi"}]
            )

        assert unparsed_tool_call_text(caught.value) == wrote
