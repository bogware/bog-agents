"""Discovery for OpenAI-compatible local servers: model lists and served context windows."""

from __future__ import annotations

import io
import json
from typing import Any
from urllib.error import URLError

import pytest

from bog_agents_cli import local_openai as lo
from bog_agents_cli.local_openai import LocalModel


class _Server:
    """A fake `urlopen`: answers by URL, records what was asked."""

    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        self.seen: list[tuple[str, str, dict[str, str]]] = []

    def __call__(self, request: Any, timeout: float | None = None) -> io.BytesIO:  # noqa: ANN401 - urlopen's signature
        url = request.full_url
        self.seen.append((request.get_method(), url, dict(request.header_items())))
        if url not in self.routes:
            raise URLError(f"no route for {url}")
        return io.BytesIO(json.dumps(self.routes[url]).encode("utf-8"))

    def urls(self) -> list[str]:
        return [url for _method, url, _headers in self.seen]


VLLM_MODELS = {
    "object": "list",
    "data": [
        {
            "id": "Qwen/Qwen2.5-Coder-32B",
            "object": "model",
            "owned_by": "vllm",
            "max_model_len": 32768,
        }
    ],
}
LLAMACPP_MODELS = {
    "object": "list",
    "data": [
        {
            "id": "qwen2.5-coder.gguf",
            "owned_by": "llamacpp",
            "meta": {"n_ctx_train": 131072, "n_vocab": 151936},
        }
    ],
}
LLAMACPP_PROPS = {
    "default_generation_settings": {"n_ctx": 8192, "params": {}},
    "total_slots": 1,
}
LMSTUDIO_MODELS = {
    "object": "list",
    "data": [
        {
            "id": "qwen2.5-7b-instruct",
            "object": "model",
            "owned_by": "organization_owner",
        }
    ],
}
LMSTUDIO_V0_LOADED = {
    "data": [
        {
            "id": "qwen2.5-7b-instruct",
            "state": "loaded",
            "max_context_length": 32768,
            "loaded_context_length": 4096,
        },
        {"id": "other", "state": "not-loaded", "max_context_length": 8192},
    ]
}
LMSTUDIO_V0_NOT_LOADED = {
    "data": [
        {
            "id": "qwen2.5-7b-instruct",
            "state": "not-loaded",
            "max_context_length": 32768,
        }
    ]
}
OLLAMA_SHOW = {
    "model_info": {"general.architecture": "qwen3", "qwen3.context_length": 40960},
    "serving_context_length": 16384,
    "parameters": "",
}


class TestBaseUrl:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("http://127.0.0.1:1234/v1", "http://127.0.0.1:1234/v1"),
            ("http://127.0.0.1:1234/v1/", "http://127.0.0.1:1234/v1"),
            ("http://127.0.0.1:1234", "http://127.0.0.1:1234/v1"),
            ("localhost:8080", "http://localhost:8080/v1"),
            ("  https://rig.example/openai/v1  ", "https://rig.example/openai/v1"),
            ("https://rig.example/openai", "https://rig.example/openai/v1"),
        ],
    )
    def test_normalizes_what_people_paste(self, raw: str, expected: str) -> None:
        assert lo.normalize_base_url(raw) == expected

    def test_an_empty_url_is_refused(self) -> None:
        with pytest.raises(ValueError, match="empty"):
            lo.normalize_base_url("   ")

    def test_server_root_drops_the_api_suffix(self) -> None:
        assert lo.server_root("http://127.0.0.1:8080/v1") == "http://127.0.0.1:8080"
        assert lo.server_root("127.0.0.1:8080") == "http://127.0.0.1:8080"


class TestParseModels:
    def test_vllm_reports_the_served_window_on_the_entry(self) -> None:
        assert lo.parse_models(VLLM_MODELS) == [
            LocalModel("Qwen/Qwen2.5-Coder-32B", served_context=32768)
        ]

    def test_llamacpp_reports_only_the_trained_maximum_there(self) -> None:
        assert lo.parse_models(LLAMACPP_MODELS) == [
            LocalModel("qwen2.5-coder.gguf", max_context=131072)
        ]

    def test_a_plain_openai_list_has_ids_only(self) -> None:
        assert lo.parse_models(LMSTUDIO_MODELS) == [LocalModel("qwen2.5-7b-instruct")]

    @pytest.mark.parametrize(
        "payload",
        [
            None,
            "nope",
            {},
            {"data": "nope"},
            {"data": [{"object": "model"}, 7, {"id": ""}]},
        ],
    )
    def test_malformed_payloads_yield_nothing(self, payload: object) -> None:
        assert lo.parse_models(payload) == []

    def test_non_numeric_context_fields_are_ignored(self) -> None:
        payload = {
            "data": [
                {"id": "m", "max_model_len": "lots", "meta": {"n_ctx_train": True}}
            ]
        }

        assert lo.parse_models(payload) == [LocalModel("m")]


class TestFetchModels:
    def test_lists_models_and_sends_the_key(self) -> None:
        server = _Server({"http://h:8000/v1/models": VLLM_MODELS})

        models = lo.fetch_models("http://h:8000", api_key="s3cret", opener=server)

        assert models == [LocalModel("Qwen/Qwen2.5-Coder-32B", served_context=32768)]
        method, url, headers = server.seen[0]
        assert (method, url) == ("GET", "http://h:8000/v1/models")
        assert headers.get("Authorization") == "Bearer s3cret"

    def test_no_key_means_no_authorization_header(self) -> None:
        server = _Server({"http://h:8000/v1/models": VLLM_MODELS})

        lo.fetch_models("http://h:8000/v1", opener=server)

        assert "Authorization" not in server.seen[0][2]

    def test_an_unreachable_server_is_none_not_an_error(self) -> None:
        assert lo.fetch_models("http://h:8000/v1", opener=_Server({})) is None

    def test_an_empty_list_is_distinct_from_unreachable(self) -> None:
        assert (
            lo.fetch_models(
                "http://h:8000/v1",
                opener=_Server({"http://h:8000/v1/models": {"data": []}}),
            )
            == []
        )


class TestChooseModel:
    def test_a_named_model_is_used_as_given(self) -> None:
        assert lo.choose_model("my-model", [LocalModel("other")]) == "my-model"

    @pytest.mark.parametrize("requested", ["auto", ""])
    def test_auto_takes_the_first_listed(self, requested: str) -> None:
        assert (
            lo.choose_model(requested, [LocalModel("first"), LocalModel("second")])
            == "first"
        )

    def test_auto_with_nothing_listed_is_none(self) -> None:
        assert lo.choose_model("auto", []) is None


class TestDetect:
    def test_the_first_answering_port_wins(self) -> None:
        server = _Server(
            {
                "http://127.0.0.1:8080/v1/models": LLAMACPP_MODELS,
                "http://127.0.0.1:8000/v1/models": VLLM_MODELS,
            }
        )

        assert lo.detect_base_url(opener=server) == (
            "llama.cpp",
            "http://127.0.0.1:8080/v1",
        )
        assert server.urls() == [
            "http://127.0.0.1:1234/v1/models",
            "http://127.0.0.1:8080/v1/models",
        ]

    def test_a_server_listing_no_model_is_skipped(self) -> None:
        server = _Server(
            {
                "http://127.0.0.1:1234/v1/models": {"data": []},
                "http://127.0.0.1:8000/v1/models": VLLM_MODELS,
            }
        )

        assert lo.detect_base_url(opener=server) == ("vLLM", "http://127.0.0.1:8000/v1")

    def test_nothing_running_is_none(self) -> None:
        assert lo.detect_base_url(opener=_Server({})) is None


class TestResolveWindow:
    def test_vllm(self) -> None:
        server = _Server({"http://h:8000/v1/models": VLLM_MODELS})

        window = lo.resolve_window(
            "http://h:8000/v1", "Qwen/Qwen2.5-Coder-32B", opener=server
        )

        assert window is not None
        assert (window.tokens, window.source) == (32768, "models-endpoint")
        assert server.urls() == [
            "http://h:8000/v1/models"
        ]  # answered by the list: no further probing

    def test_lmstudio_reports_what_is_loaded_not_the_models_maximum(self) -> None:
        server = _Server(
            {
                "http://h:1234/v1/models": LMSTUDIO_MODELS,
                "http://h:1234/api/v0/models": LMSTUDIO_V0_LOADED,
            }
        )

        window = lo.resolve_window(
            "http://h:1234/v1", "qwen2.5-7b-instruct", opener=server
        )

        assert window is not None
        assert (window.tokens, window.source, window.max_context) == (
            4096,
            "lmstudio-loaded",
            32768,
        )

    def test_lmstudio_model_that_is_not_loaded_has_no_known_window(self) -> None:
        server = _Server(
            {
                "http://h:1234/v1/models": LMSTUDIO_MODELS,
                "http://h:1234/api/v0/models": LMSTUDIO_V0_NOT_LOADED,
            }
        )

        assert (
            lo.resolve_window("http://h:1234/v1", "qwen2.5-7b-instruct", opener=server)
            is None
        )

    def test_llamacpp_reports_the_slot_context_and_the_trained_maximum(self) -> None:
        server = _Server(
            {
                "http://h:8080/v1/models": LLAMACPP_MODELS,
                "http://h:8080/props": LLAMACPP_PROPS,
            }
        )

        window = lo.resolve_window(
            "http://h:8080/v1", "qwen2.5-coder.gguf", opener=server
        )

        assert window is not None
        assert (window.tokens, window.source, window.max_context) == (
            8192,
            "llamacpp-n_ctx",
            131072,
        )

    def test_ollama_behind_the_openai_endpoint_falls_back_to_its_own_api(self) -> None:
        server = _Server(
            {
                "http://h:11434/v1/models": {"data": [{"id": "qwen3:0.6b"}]},
                "http://h:11434/api/show": OLLAMA_SHOW,
            }
        )

        window = lo.resolve_window("http://h:11434/v1", "qwen3:0.6b", opener=server)

        assert window is not None
        assert (window.tokens, window.source, window.max_context) == (
            16384,
            "server-default",
            40960,
        )

    def test_a_server_that_says_nothing_yields_none(self) -> None:
        server = _Server({"http://h:9000/v1/models": {"data": [{"id": "m"}]}})

        assert lo.resolve_window("http://h:9000/v1", "m", opener=server) is None

    def test_an_unreachable_server_yields_none(self) -> None:
        assert lo.resolve_window("http://h:9000/v1", "m", opener=_Server({})) is None

    def test_the_key_is_sent_to_every_probe(self) -> None:
        server = _Server(
            {
                "http://h:8080/v1/models": LLAMACPP_MODELS,
                "http://h:8080/props": LLAMACPP_PROPS,
            }
        )

        lo.resolve_window(
            "http://h:8080/v1", "qwen2.5-coder.gguf", api_key="k", opener=server
        )

        assert all(
            headers.get("Authorization") == "Bearer k"
            for _method, _url, headers in server.seen
        )
