"""CLI glue for the `local` provider: where the server is, and the model that talks to it.

`local_openai` is the pure half (parse, probe, resolve the window). This
module reads the user's configuration and builds the `ChatOpenAI` instance.

A provider is OpenAI-compatible when it is the built-in `local`, or when its
`[models.providers.<name>]` block sets `openai_compatible = true`, which is
how two servers are configured side by side:

    [models.providers.lmstudio]
    openai_compatible = true
    base_url = "http://127.0.0.1:1234/v1"

    [models.providers.rig]
    openai_compatible = true
    base_url = "http://10.0.0.7:8000/v1"
    api_key_env = "RIG_API_KEY"
"""

from __future__ import annotations

import logging
import os
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from bog_agents_cli import _env_vars, local_openai, local_runtime
from bog_agents_cli.local_openai import AUTO_MODEL, LOCAL_PROVIDER, PLACEHOLDER_API_KEY

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel

    from bog_agents_cli.local_runtime import ContextWindow

logger = logging.getLogger(__name__)


class LocalServerError(Exception):
    """The local server could not be found or lists no model. The message is user-facing."""


def is_openai_compatible(provider: str | None) -> bool:
    """Whether `provider` is served through the generic OpenAI-compatible path."""
    if not provider:
        return False
    if provider == LOCAL_PROVIDER:
        return True
    try:
        from bog_agents_cli.model_config import ModelConfig

        block = ModelConfig.load().providers.get(provider)
    except Exception:
        logger.debug("could not read provider config for %s", provider, exc_info=True)
        return False
    return bool(block and block.get("openai_compatible"))


def configured_base_url(provider: str, configured: str | None = None) -> str | None:
    """The base URL the user set for `provider`, normalized; `None` when they set none.

    Args:
        provider: Provider name.
        configured: The `base_url` from the provider's config block, if any.

    Returns:
        The config block's URL, else `BOG_AGENTS_LOCAL_BASE_URL` for the
        built-in `local` provider, else `None`.
    """
    raw = configured
    if not raw and provider == LOCAL_PROVIDER:
        raw = os.environ.get(_env_vars.LOCAL_BASE_URL)
    if not raw or not raw.strip():
        return None
    return local_runtime.prefer_ipv4_loopback(local_openai.normalize_base_url(raw))


def resolve_base_url(provider: str, configured: str | None = None) -> str:
    """Find the server for `provider`.

    Args:
        provider: Provider name.
        configured: The `base_url` from the provider's config block, if any.

    Returns:
        The configured URL, or for `local` with nothing configured the first
        well-known port that answers.

    Raises:
        LocalServerError: If nothing is configured and no server was found.
    """
    url = configured_base_url(provider, configured)
    if url:
        return url
    if provider == LOCAL_PROVIDER:
        found = local_openai.detect_base_url()
        if found:
            name, detected = found
            logger.info("Using the %s server found at %s", name, detected)
            return detected
        tried = ", ".join(
            f"{name} ({candidate})"
            for name, candidate in local_openai.WELL_KNOWN_BASE_URLS
        )
        msg = (
            f"No local model server found. Tried {tried}. Start one, or point at it with "
            f"`{_env_vars.LOCAL_BASE_URL}=http://host:port/v1` or `base_url` in the `models.providers.local` table of config.toml."
        )
        raise LocalServerError(msg)
    msg = f"Provider '{provider}' is marked `openai_compatible` but has no `base_url` in config.toml."
    raise LocalServerError(msg)


def build_model(
    model_name: str, provider: str, kwargs: dict[str, Any]
) -> tuple[BaseChatModel, str]:
    """Create the chat model for an OpenAI-compatible local server.

    Args:
        model_name: The model id, or `auto` for whatever the server is serving.
        provider: Provider name.
        kwargs: Provider kwargs from config (`base_url`, `api_key`, params). Not mutated.

    Returns:
        The model and the model id actually used.

    Raises:
        LocalServerError: If the server cannot be found, or `auto` was asked
            for and the server lists no model.
    """
    from langchain_openai import ChatOpenAI

    params = dict(kwargs)
    params.pop("openai_compatible", None)
    base_url = resolve_base_url(provider, params.pop("base_url", None))
    api_key = params.pop("api_key", None) or PLACEHOLDER_API_KEY

    resolved = model_name
    if not model_name or model_name == AUTO_MODEL:
        listed = local_openai.fetch_models(base_url, api_key=api_key)
        chosen = local_openai.choose_model(model_name, listed or [])
        if chosen is None:
            state = "did not answer" if listed is None else "lists no model"
            msg = f"The server at {base_url} {state}. Load a model there, or name one: `{provider}:<model-id>`."
            raise LocalServerError(msg)
        resolved = chosen

    # Chat Completions, not the Responses API: it is the one every local
    # runtime implements. `stream_usage` asks for token counts on the final
    # stream chunk, which the status bar and the cost ledger read.
    params.setdefault("use_responses_api", False)
    params.setdefault("stream_usage", True)
    model = ChatOpenAI(model=resolved, base_url=base_url, api_key=api_key, **params)
    return model, resolved


def served_window(model: object, model_name: str) -> ContextWindow | None:
    """Ask the server behind `model` how much context it serves for `model_name`; `None` when unknown."""
    base_url = getattr(model, "openai_api_base", None) or getattr(
        model, "base_url", None
    )
    if not base_url:
        return None
    secret = getattr(model, "openai_api_key", None)
    api_key = secret.get_secret_value() if hasattr(secret, "get_secret_value") else None
    if api_key == PLACEHOLDER_API_KEY:
        api_key = None
    return local_openai.resolve_window(str(base_url), model_name, api_key=api_key)


@lru_cache(maxsize=8)
def _listed_models(base_url: str, api_key: str | None) -> tuple[str, ...]:
    listed = local_openai.fetch_models(base_url, api_key=api_key, timeout=1.0)
    return tuple(model.id for model in listed or [])


def clear_cache() -> None:
    """Forget the model lists fetched for the picker."""
    _listed_models.cache_clear()


def discover_models() -> dict[str, list[str]]:
    """Models offered by every OpenAI-compatible server the user has configured.

    Only configured servers are asked. Probing well-known ports here would
    add a delay to every model-picker open on machines that run none of them.

    Returns:
        Provider name to model ids. Providers whose server is down are absent.
    """
    found: dict[str, list[str]] = {}
    try:
        from bog_agents_cli.model_config import ModelConfig

        config = ModelConfig.load()
        providers = {
            name
            for name, block in config.providers.items()
            if block.get("openai_compatible")
        } | {LOCAL_PROVIDER}
        for provider in sorted(providers):
            try:
                url = configured_base_url(provider, config.get_base_url(provider))
            except ValueError:
                continue
            if not url:
                continue
            key_env = config.get_api_key_env(provider)
            models = _listed_models(url, os.environ.get(key_env) if key_env else None)
            if models:
                found[provider] = list(models)
    except Exception:
        logger.debug("local model discovery failed", exc_info=True)
    return found
