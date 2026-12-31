"""The `local` provider end to end, against a real loopback server speaking the OpenAI chat API."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler
from typing import TYPE_CHECKING, Any, ClassVar

import pytest

from bog_agents_cli import _env_vars, local_openai, local_provider, model_config
from bog_agents_cli.config import create_model
from bog_agents_cli.mcp_loopback import LoopbackHTTPServer
from bog_agents_cli.model_config import ModelConfigError, has_provider_credentials

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

MODEL_ID = "qwen2.5-coder-7b.gguf"
SERVED_CONTEXT = 24_576
TRAINED_CONTEXT = 131_072


@pytest.fixture(autouse=True)
def _allow_real_sockets() -> Iterator[None]:
    """The fake server binds a real `127.0.0.1` socket, which CI's `--disable-socket` blocks."""
    try:
        import pytest_socket
    except ImportError:
        yield
        return
    pytest_socket.enable_socket()
    yield


class _FakeRuntime(BaseHTTPRequestHandler):
    """A llama.cpp-shaped server: `/v1/models`, `/props`, `/v1/chat/completions` (plain and streamed)."""

    requests: ClassVar[list[dict[str, Any]]] = []
    headers_seen: ClassVar[list[dict[str, str]]] = []
    reply: ClassVar[str] = "pong"
    required_key: ClassVar[str | None] = None

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - BaseHTTPRequestHandler's signature
        """Keep the test output quiet."""

    def _json(self, payload: object, status: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        if (
            self.required_key is None
            or self.headers.get("Authorization") == f"Bearer {self.required_key}"
        ):
            return True
        self._json({"error": {"message": "bad key"}}, status=401)
        return False

    def do_GET(self) -> None:
        if not self._authorized():
            return
        if self.path == "/v1/models":
            self._json(
                {
                    "object": "list",
                    "data": [
                        {
                            "id": MODEL_ID,
                            "object": "model",
                            "owned_by": "llamacpp",
                            "meta": {"n_ctx_train": TRAINED_CONTEXT},
                        }
                    ],
                }
            )
        elif self.path == "/props":
            self._json(
                {
                    "default_generation_settings": {"n_ctx": SERVED_CONTEXT},
                    "total_slots": 1,
                }
            )
        else:
            self._json({"error": "not found"}, status=404)

    def do_POST(self) -> None:
        body = json.loads(
            self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}"
        )
        if self.path != "/v1/chat/completions":
            self._json({"error": "not found"}, status=404)
            return
        if not self._authorized():
            return
        type(self).requests.append(body)
        type(self).headers_seen.append(
            {key.lower(): value for key, value in self.headers.items()}
        )
        usage = {"prompt_tokens": 11, "completion_tokens": 1, "total_tokens": 12}
        if not body.get("stream"):
            message = {"role": "assistant", "content": self.reply}
            self._json(
                {
                    "id": "c1",
                    "object": "chat.completion",
                    "model": MODEL_ID,
                    "choices": [
                        {"index": 0, "message": message, "finish_reason": "stop"}
                    ],
                    "usage": usage,
                }
            )
            return
        base = {"id": "c1", "object": "chat.completion.chunk", "model": MODEL_ID}
        chunks: list[dict[str, Any]] = [
            {
                **base,
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": ""},
                        "finish_reason": None,
                    }
                ],
            },
            {
                **base,
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": self.reply},
                        "finish_reason": None,
                    }
                ],
            },
            {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]
        if (body.get("stream_options") or {}).get("include_usage"):
            chunks.append({**base, "choices": [], "usage": usage})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for chunk in chunks:
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


@pytest.fixture
def runtime() -> Iterator[str]:
    """Start the fake runtime; yields its address without the `/v1` suffix."""
    _FakeRuntime.requests = []
    _FakeRuntime.headers_seen = []
    _FakeRuntime.reply = "pong"
    _FakeRuntime.required_key = None
    # Not the stdlib server: its reverse DNS lookup at bind time stalls on macOS.
    server = LoopbackHTTPServer(("127.0.0.1", 0), _FakeRuntime)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture(autouse=True)
def _clean_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """An isolated `config.toml` and no local-server settings leaking in from the environment."""
    path = tmp_path / "config.toml"
    monkeypatch.setattr(model_config, "DEFAULT_CONFIG_PATH", path)
    monkeypatch.delenv(_env_vars.LOCAL_BASE_URL, raising=False)
    model_config.clear_caches()
    local_provider.clear_cache()
    yield path
    model_config.clear_caches()
    local_provider.clear_cache()


class TestCreateModel:
    def test_local_auto_uses_the_model_the_server_is_serving(
        self, runtime: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from langchain_openai import ChatOpenAI

        monkeypatch.setenv(_env_vars.LOCAL_BASE_URL, runtime)

        result = create_model("local:auto")

        assert isinstance(result.model, ChatOpenAI)
        assert result.provider == "local"
        assert result.model_name == MODEL_ID
        assert result.model.model_name == MODEL_ID
        assert str(result.model.openai_api_base) == f"{runtime}/v1"
        assert result.model.use_responses_api is False

    def test_the_served_window_becomes_the_models_context_limit(
        self, runtime: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(_env_vars.LOCAL_BASE_URL, runtime)

        result = create_model(f"local:{MODEL_ID}")

        # What the server will serve (`/props`), not what the model was trained with.
        assert (result.model.profile or {}).get("max_input_tokens") == SERVED_CONTEXT
        assert result.context_limit == SERVED_CONTEXT

    def test_a_real_round_trip_uses_chat_completions_and_needs_no_key(
        self, runtime: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(_env_vars.LOCAL_BASE_URL, runtime)
        model = create_model(f"local:{MODEL_ID}").model

        reply = model.invoke("say the word")

        assert reply.content == "pong"
        assert _FakeRuntime.requests[-1]["model"] == MODEL_ID
        assert _FakeRuntime.requests[-1]["messages"][-1] == {
            "role": "user",
            "content": "say the word",
        }
        assert (
            _FakeRuntime.headers_seen[-1]["authorization"]
            == f"Bearer {local_openai.PLACEHOLDER_API_KEY}"
        )

    def test_streaming_reports_token_usage(
        self, runtime: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(_env_vars.LOCAL_BASE_URL, runtime)
        model = create_model(f"local:{MODEL_ID}").model

        chunks = list(model.stream("say the word"))

        assert "".join(str(chunk.content) for chunk in chunks) == "pong"
        usage = [chunk.usage_metadata for chunk in chunks if chunk.usage_metadata]
        assert usage
        assert usage[-1]["input_tokens"] == 11
        assert _FakeRuntime.requests[-1]["stream_options"] == {"include_usage": True}

    def test_a_named_block_reaches_a_second_server_with_its_key(
        self, runtime: str, _clean_config: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _FakeRuntime.required_key = "rig-secret"
        monkeypatch.setenv("RIG_API_KEY", "rig-secret")
        _clean_config.write_text(
            f'[models.providers.rig]\nopenai_compatible = true\nbase_url = "{runtime}"\napi_key_env = "RIG_API_KEY"\n',
            encoding="utf-8",
        )
        model_config.clear_caches()

        result = create_model(f"rig:{MODEL_ID}")

        assert result.provider == "rig"
        assert result.model.invoke("hi").content == "pong"
        assert _FakeRuntime.headers_seen[-1]["authorization"] == "Bearer rig-secret"
        assert (result.model.profile or {}).get("max_input_tokens") == SERVED_CONTEXT

    def test_a_configured_limit_below_the_served_window_stands(
        self, runtime: str, _clean_config: Path
    ) -> None:
        _clean_config.write_text(
            f'[models.providers.local]\nbase_url = "{runtime}/v1"\n\n[models.providers.local.profile]\nmax_input_tokens = 8000\n',
            encoding="utf-8",
        )
        model_config.clear_caches()

        result = create_model(f"local:{MODEL_ID}")

        assert (result.model.profile or {}).get("max_input_tokens") == 8000


class TestServerNotFound:
    def test_nothing_configured_and_nothing_running_explains_what_to_do(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(local_openai, "detect_base_url", lambda *_a, **_k: None)

        with pytest.raises(ModelConfigError) as excinfo:
            create_model("local:auto")

        message = str(excinfo.value)
        assert "No local model server found" in message
        assert "LM Studio" in message
        assert _env_vars.LOCAL_BASE_URL in message

    def test_a_well_known_port_is_used_when_nothing_is_configured(
        self, runtime: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            local_openai, "WELL_KNOWN_BASE_URLS", (("fake runtime", f"{runtime}/v1"),)
        )
        monkeypatch.setattr(
            local_openai,
            "detect_base_url",
            lambda *_a, **_k: ("fake runtime", f"{runtime}/v1"),
        )

        result = create_model("local:auto")

        assert result.model_name == MODEL_ID
        assert str(result.model.openai_api_base) == f"{runtime}/v1"

    def test_auto_against_a_server_that_is_down_names_the_address(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(_env_vars.LOCAL_BASE_URL, "http://127.0.0.1:9/v1")

        with pytest.raises(
            ModelConfigError, match=r"http://127\.0\.0\.1:9/v1 did not answer"
        ):
            create_model("local:auto")

    def test_a_compatible_block_without_a_url_is_a_config_error(
        self, _clean_config: Path
    ) -> None:
        _clean_config.write_text(
            "[models.providers.rig]\nopenai_compatible = true\n", encoding="utf-8"
        )
        model_config.clear_caches()

        with pytest.raises(ModelConfigError, match="no `base_url`"):
            create_model("rig:some-model")


class TestPickerAndCredentials:
    def test_configured_servers_contribute_their_models(
        self, runtime: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(_env_vars.LOCAL_BASE_URL, runtime)

        assert local_provider.discover_models() == {"local": [MODEL_ID]}

    def test_nothing_is_probed_when_nothing_is_configured(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _fail(*_args: object, **_kwargs: object) -> None:
            msg = "the picker must not probe ports"
            raise AssertionError(msg)

        monkeypatch.setattr(local_openai, "detect_base_url", _fail)
        monkeypatch.setattr(local_openai, "fetch_models", _fail)

        assert local_provider.discover_models() == {}

    def test_a_local_server_needs_no_credentials(self) -> None:
        assert has_provider_credentials("local") is True

    def test_other_unknown_providers_are_still_unknown(self) -> None:
        assert has_provider_credentials("definitely-not-a-provider") is None


class TestHeadlessRun:
    async def test_a_headless_turn_runs_against_the_local_server(
        self,
        runtime: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from bog_agents_cli.non_interactive import run_non_interactive

        (tmp_path / ".git").mkdir()
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv(_env_vars.LOCAL_BASE_URL, runtime)
        monkeypatch.delenv(_env_vars.HEADLESS_IN_PROCESS, raising=False)

        code = await run_non_interactive(
            message="say the word", model_name="local:auto", quiet=True, no_mcp=True
        )

        assert code == 0
        assert "pong" in capsys.readouterr().out
        request = _FakeRuntime.requests[-1]
        assert request["model"] == MODEL_ID
        assert request["messages"][0]["role"] == "system"
        assert request["messages"][-1] == {"role": "user", "content": "say the word"}
        tool_names = {tool["function"]["name"] for tool in request.get("tools", [])}
        assert {"read_file", "edit_file"} <= tool_names
        # A 24K window selects the lean profile: the niche and deferred tools stay out of the request.
        assert len(tool_names) < 20
