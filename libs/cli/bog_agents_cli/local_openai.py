"""One provider for every local runtime that speaks the OpenAI chat API.

LM Studio, the llama.cpp server and vLLM (and Ollama, on `/v1`) all serve
`/v1/chat/completions` and `/v1/models`. `local:<model>` talks to any of them
through `ChatOpenAI`, so none needs its own provider package or a hand-written
`class_path` block.

What they do not share is how to ask for the context window they are serving,
which decides whether the prompt is silently truncated (see `local_runtime`).
Each runtime reports it somewhere different:

- vLLM: `max_model_len` on the `/v1/models` entry.
- LM Studio: `loaded_context_length` (what is loaded now) and
  `max_context_length` on `/api/v0/models`.
- llama.cpp: `default_generation_settings.n_ctx` on `/props`; the model's
  trained maximum is `meta.n_ctx_train` on the `/v1/models` entry.
- Ollama: `/api/show`, handled by `local_runtime`.

`resolve_window` tries them in that order and returns the first answer. Pure:
the HTTP opener is injected, and every failure means "unknown", never an error.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, urlopen

from bog_agents_cli.local_runtime import (
    ContextWindow,
    _positive_int,
    fetch_ollama_show,
    resolve_ollama_window,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

logger = logging.getLogger(__name__)

LOCAL_PROVIDER = "local"
"""The built-in provider name: `local:<model>`."""

AUTO_MODEL = "auto"
"""`local:auto` picks the model the server is serving."""

PLACEHOLDER_API_KEY = "local"
"""Sent as the bearer token when none is configured."""

WELL_KNOWN_BASE_URLS: tuple[tuple[str, str], ...] = (
    ("LM Studio", "http://127.0.0.1:1234/v1"),
    ("llama.cpp", "http://127.0.0.1:8080/v1"),
    ("vLLM", "http://127.0.0.1:8000/v1"),
)
"""Default ports, tried in order when no base URL is configured."""

_API_SUFFIX = "/v1"


@dataclass(frozen=True, slots=True)
class LocalModel:
    """One entry from `/v1/models`.

    Attributes:
        id: The id to send as `model`.
        served_context: The window the server reports it will serve, if it says.
        max_context: The model's trained maximum, if the server reports it.
    """

    id: str
    served_context: int | None = None
    max_context: int | None = None


def normalize_base_url(url: str) -> str:
    """Return an OpenAI-style base URL ending in `/v1`.

    Accepts what people paste: with or without a scheme, with or without the
    `/v1` suffix, with a trailing slash.

    Args:
        url: A server address such as `localhost:1234` or `http://host:8000/v1/`.

    Returns:
        The normalized base URL.

    Raises:
        ValueError: If `url` is empty.
    """
    cleaned = url.strip()
    if not cleaned:
        msg = "base URL is empty"
        raise ValueError(msg)
    if "://" not in cleaned:
        cleaned = f"http://{cleaned}"
    parts = urlsplit(cleaned)
    path = parts.path.rstrip("/")
    if not path.endswith(_API_SUFFIX):
        path += _API_SUFFIX
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def server_root(base_url: str) -> str:
    """The server address without the `/v1` suffix, for runtime-native endpoints."""
    normalized = normalize_base_url(base_url)
    return normalized[: -len(_API_SUFFIX)]


def _get_json(
    url: str, *, api_key: str | None, timeout: float, opener: Callable[..., Any]
) -> Any | None:  # noqa: ANN401 - arbitrary JSON
    """GET a JSON document; `None` on any failure."""
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        with opener(
            Request(url, headers=headers, method="GET"), timeout=timeout
        ) as response:
            return json.loads(response.read().decode("utf-8"))
    except (
        Exception
    ):  # unreachable, 404, bad JSON: all mean "this server does not answer that"
        logger.debug("GET %s failed", url, exc_info=True)
        return None


def _entries(payload: object) -> list[Mapping[str, Any]]:
    """The model entries of a `/v1/models`-shaped payload (`{"data": [...]}` or a bare list)."""
    data = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(data, list):
        return []
    return [entry for entry in data if isinstance(entry, dict)]


def parse_models(payload: object) -> list[LocalModel]:
    """Parse a `/v1/models` response, picking up the context fields runtimes add to it.

    Args:
        payload: The decoded JSON body.

    Returns:
        The models, in server order. Entries without an id are skipped.
    """
    models: list[LocalModel] = []
    for entry in _entries(payload):
        model_id = entry.get("id")
        if not isinstance(model_id, str) or not model_id:
            continue
        meta = entry.get("meta")
        trained = (
            _positive_int(meta.get("n_ctx_train")) if isinstance(meta, dict) else None
        )
        models.append(
            LocalModel(
                id=model_id,
                served_context=_positive_int(entry.get("max_model_len"))
                or _positive_int(entry.get("loaded_context_length")),
                max_context=_positive_int(entry.get("max_context_length")) or trained,
            )
        )
    return models


def fetch_models(
    base_url: str,
    *,
    api_key: str | None = None,
    timeout: float = 2.0,
    opener: Callable[..., Any] = urlopen,
) -> list[LocalModel] | None:
    """List the models a server offers.

    Args:
        base_url: The server's OpenAI-style base URL.
        api_key: Bearer token, for servers started with one.
        timeout: Seconds to wait.
        opener: `urlopen`-compatible callable (injected in tests).

    Returns:
        The models, or `None` when the server did not answer.
    """
    payload = _get_json(
        f"{normalize_base_url(base_url)}/models",
        api_key=api_key,
        timeout=timeout,
        opener=opener,
    )
    if payload is None:
        return None
    return parse_models(payload)


def choose_model(requested: str, models: Sequence[LocalModel]) -> str | None:
    """Resolve the model id to send.

    Args:
        requested: What the user asked for; `auto` or empty means "whatever is served".
        models: What the server lists.

    Returns:
        The id, or `None` when `auto` was asked for and the server lists nothing.
    """
    if requested and requested != AUTO_MODEL:
        return requested
    return models[0].id if models else None


def detect_base_url(
    candidates: Sequence[tuple[str, str]] = WELL_KNOWN_BASE_URLS,
    *,
    timeout: float = 0.4,
    opener: Callable[..., Any] = urlopen,
) -> tuple[str, str] | None:
    """Find a local server on a well-known port.

    Args:
        candidates: `(runtime name, base URL)` pairs to try in order.
        timeout: Seconds to wait for each.
        opener: `urlopen`-compatible callable (injected in tests).

    Returns:
        The first `(runtime name, base URL)` whose `/v1/models` lists a model, or `None`.
    """
    for name, base_url in candidates:
        if fetch_models(base_url, timeout=timeout, opener=opener):
            return name, base_url
    return None


def _lmstudio_window(
    root: str,
    model: str,
    *,
    api_key: str | None,
    timeout: float,
    opener: Callable[..., Any],
) -> ContextWindow | None:
    payload = _get_json(
        f"{root}/api/v0/models", api_key=api_key, timeout=timeout, opener=opener
    )
    for entry in _entries(payload):
        if entry.get("id") != model:
            continue
        maximum = _positive_int(entry.get("max_context_length"))
        loaded = _positive_int(entry.get("loaded_context_length"))
        if loaded is not None:
            return ContextWindow(loaded, "lmstudio-loaded", maximum)
        # Not loaded yet: LM Studio loads on first request with its own
        # default, which the API does not report, so the window is unknown.
        return None
    return None


def _llamacpp_window(
    root: str,
    *,
    api_key: str | None,
    timeout: float,
    opener: Callable[..., Any],
    max_context: int | None,
) -> ContextWindow | None:
    payload = _get_json(
        f"{root}/props", api_key=api_key, timeout=timeout, opener=opener
    )
    settings = (
        payload.get("default_generation_settings")
        if isinstance(payload, dict)
        else None
    )
    served = (
        _positive_int(settings.get("n_ctx")) if isinstance(settings, dict) else None
    )
    if served is None:
        return None
    return ContextWindow(served, "llamacpp-n_ctx", max_context)


def resolve_window(
    base_url: str,
    model: str,
    *,
    api_key: str | None = None,
    timeout: float = 2.0,
    opener: Callable[..., Any] = urlopen,
) -> ContextWindow | None:
    """Ask a local server how much context it will serve for `model`.

    Args:
        base_url: The server's OpenAI-style base URL.
        model: The model id.
        api_key: Bearer token, for servers started with one.
        timeout: Seconds to wait per request.
        opener: `urlopen`-compatible callable (injected in tests).

    Returns:
        The window and where it was read from, or `None` when the server does
        not say: the caller then leaves the model's profile alone.
    """
    try:
        root = server_root(base_url)
    except ValueError:
        return None
    listed = (
        fetch_models(base_url, api_key=api_key, timeout=timeout, opener=opener) or []
    )
    entry = next((candidate for candidate in listed if candidate.id == model), None)
    if entry is not None and entry.served_context is not None:
        return ContextWindow(entry.served_context, "models-endpoint", entry.max_context)
    max_context = entry.max_context if entry is not None else None

    window = _lmstudio_window(
        root, model, api_key=api_key, timeout=timeout, opener=opener
    )
    if window is not None:
        return window
    window = _llamacpp_window(
        root, api_key=api_key, timeout=timeout, opener=opener, max_context=max_context
    )
    if window is not None:
        return window
    # Ollama's `/v1` takes no `num_ctx`, so the Modelfile or the server default applies.
    return resolve_ollama_window(
        fetch_ollama_show(model, root, timeout=timeout, opener=opener)
    )
