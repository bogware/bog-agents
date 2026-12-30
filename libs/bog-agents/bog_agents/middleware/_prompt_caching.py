"""Anthropic prompt caching that does not load the Anthropic SDK for other providers.

`create_agent` appends a prompt-caching middleware to every stack; for a
non-Anthropic model it does nothing. The upstream class lives in
`langchain_anthropic.middleware`, and importing it imports the `anthropic`
SDK, whose several thousand generated type modules take seconds to load. A
session on Ollama, OpenAI or Bedrock paid that on every process start for a
middleware that then stepped aside.

`AnthropicPromptCachingMiddleware` here is a stand-in for the same slot. It
forwards to the upstream middleware only once `langchain_anthropic` has been
imported by something else. That loses nothing: a model can only be a
`ChatAnthropic` if that package is already loaded, and for every other model
the upstream middleware is a pass-through.

The class deliberately keeps the upstream name. Harness profiles
(`excluded_middleware`), the canonical-order checks and langchain's
duplicate-middleware guard all key on the class name, so the slot behaves
exactly as before.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Any

from langchain.agents.middleware.types import AgentMiddleware

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from langchain.agents.middleware.types import ModelRequest, ModelResponse

_ANTHROPIC_PACKAGE = "langchain_anthropic"
_CACHING_CLASS_NAME = "AnthropicPromptCachingMiddleware"


def is_chat_anthropic(model: object) -> bool:
    """Return whether `model` is a `ChatAnthropic`, without importing `langchain_anthropic`.

    Args:
        model: Any object, typically a chat model.

    Returns:
        `True` for a `ChatAnthropic` instance (subclasses included). When the
        package has not been imported no such instance can exist, so the
        answer is `False` without loading it.
    """
    package = sys.modules.get(_ANTHROPIC_PACKAGE)
    chat_anthropic = getattr(package, "ChatAnthropic", None)
    return chat_anthropic is not None and isinstance(model, chat_anthropic)


def is_prompt_caching_middleware(middleware: object) -> bool:
    """Return whether `middleware` fills the Anthropic prompt-caching slot.

    Matches the upstream class, this module's stand-in and subclasses of
    either, by class name, so the check never imports `langchain_anthropic`.
    """
    return any(cls.__name__ == _CACHING_CLASS_NAME for cls in type(middleware).__mro__)


class AnthropicPromptCachingMiddleware(AgentMiddleware):
    """Apply Anthropic prompt caching, loading the Anthropic SDK only when it is already in use.

    Accepts the upstream constructor arguments unchanged. With
    `unsupported_model_behavior="ignore"` (what `create_agent` passes) the
    upstream middleware is created on the first model call made after
    `langchain_anthropic` has been imported; until then every call passes
    straight through. With `"warn"` or `"raise"` the upstream middleware must
    see every call to report unsupported models, so it is created immediately.
    """

    def __init__(self, **kwargs: Any) -> None:
        """Store the upstream constructor arguments.

        Args:
            **kwargs: Arguments for `langchain_anthropic.middleware.AnthropicPromptCachingMiddleware`
                (`type`, `ttl`, `min_messages_to_cache`, `unsupported_model_behavior`).
        """
        super().__init__()
        self._kwargs = kwargs
        self._delegate: AgentMiddleware | None = None
        if kwargs.get("unsupported_model_behavior", "warn") != "ignore":
            self._delegate = self._create_delegate()

    def _create_delegate(self) -> AgentMiddleware:
        from langchain_anthropic.middleware import AnthropicPromptCachingMiddleware as Upstream

        return Upstream(**self._kwargs)

    def _upstream(self) -> AgentMiddleware | None:
        """Return the upstream middleware, or `None` while no Anthropic model can exist."""
        if self._delegate is None and _ANTHROPIC_PACKAGE in sys.modules:
            self._delegate = self._create_delegate()
        return self._delegate

    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> Any:
        """Cache the prompt prefix for Anthropic models; pass every other call through."""
        upstream = self._upstream()
        if upstream is None:
            return handler(request)
        return upstream.wrap_model_call(request, handler)

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> Any:
        """Async twin of `wrap_model_call`."""
        upstream = self._upstream()
        if upstream is None:
            return await handler(request)
        return await upstream.awrap_model_call(request, handler)
