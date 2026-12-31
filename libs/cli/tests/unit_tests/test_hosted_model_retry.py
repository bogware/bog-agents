"""A hosted model whose client never retries gets a bounded retry of its own."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from bog_agents.token_audit import RecordingChatModel

from bog_agents_cli import agent as agent_module
from bog_agents_cli.agent import _client_never_retries

if TYPE_CHECKING:
    from pathlib import Path


class _SingleAttemptModel(RecordingChatModel):
    """Stands in for the Anthropic client as the CLI builds it."""

    max_retries: int = 0


class _SdkRetriesModel(RecordingChatModel):
    """Stands in for a client that keeps its SDK's retries."""

    max_retries: int = 2


class _RefusedError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.status_code = status


def _retry_middleware(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model: RecordingChatModel,
    provider: str,
) -> list[Any]:
    from bog_agents import graph as graph_module

    from bog_agents_cli.agent import create_cli_agent

    found: list[Any] = []
    original = graph_module._validate_middleware_ordering

    def _spy(middleware_list: list[Any]) -> None:
        found.extend(
            m for m in middleware_list if type(m).__name__ == "ProviderRetryMiddleware"
        )
        return original(middleware_list)

    monkeypatch.setattr(agent_module.settings, "model_provider", provider)
    monkeypatch.setattr(graph_module, "_validate_middleware_ordering", _spy)
    create_cli_agent(model=model, assistant_id="agent", auto_approve=True, cwd=tmp_path)
    return found


class TestClientNeverRetries:
    def test_zero_retries_means_a_single_attempt(self) -> None:
        assert _client_never_retries(_SingleAttemptModel()) is True

    @pytest.mark.parametrize("retries", [1, 2, None, "0", False])
    def test_anything_else_keeps_the_clients_own_retries(self, retries: object) -> None:
        model = type("Model", (), {"max_retries": retries})()

        assert _client_never_retries(model) is False

    def test_a_model_without_the_setting_is_left_alone(self) -> None:
        assert _client_never_retries(RecordingChatModel()) is False


class TestHostedModelRetry:
    def test_a_single_attempt_client_gets_the_retry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (retry,) = _retry_middleware(
            tmp_path, monkeypatch, _SingleAttemptModel(), "anthropic"
        )

        assert retry._max_attempts == agent_module._HOSTED_MODEL_ATTEMPTS
        assert retry._max_delay_s == agent_module._HOSTED_RETRY_MAX_WAIT_S
        assert retry._retry_on(_RefusedError(529)) is True
        assert retry._retry_on(_RefusedError(429)) is True
        assert retry._retry_on(_RefusedError(401)) is False
        assert retry._retry_on(TimeoutError()) is False
        assert retry._delay_for is not None

    def test_a_client_with_its_own_retries_gets_no_second_layer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert (
            _retry_middleware(tmp_path, monkeypatch, _SdkRetriesModel(), "openai") == []
        )

    def test_with_fallbacks_a_rate_limit_is_left_to_the_failover(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            agent_module, "_configured_fallbacks", lambda: ["ollama:gpt-oss:20b"]
        )

        (retry,) = _retry_middleware(
            tmp_path, monkeypatch, _SingleAttemptModel(), "anthropic"
        )

        assert retry._retry_on(_RefusedError(429)) is False
        assert retry._retry_on(_RefusedError(529)) is True

    def test_a_local_model_keeps_the_local_policy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (retry,) = _retry_middleware(
            tmp_path, monkeypatch, _SingleAttemptModel(), "ollama"
        )

        assert retry._max_delay_s == 2.0
        assert retry._delay_for is None
