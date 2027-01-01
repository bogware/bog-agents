"""Extended Thinking middleware — enables deep reasoning on supported models.

Activates the model's extended thinking / reasoning mode so it reasons
step-by-step before producing its final answer. This yields measurably
better results on complex architectural, debugging, and planning tasks.

Supported providers
-------------------
- **Anthropic, Claude 4.6 and later** (Opus 4.6+, Sonnet 4.6+, Haiku 5.5,
  Fable): ``thinking={"type": "adaptive"}``. These models reject a token
  budget (Opus 4.7 and later with a 400), and the model decides how much to
  think; depth is set with the effort level, not here.
- **Anthropic, earlier** (Claude 3.7, Opus 4.0 to 4.5, Sonnet 4.0 and 4.5,
  Haiku 4.5): ``thinking={"type": "enabled", "budget_tokens": N}``. These
  reject adaptive thinking.
- **Google Gemini 2.5**:
  Uses ``generation_config={"thinking_config": {"thinking_budget": N}}``.
- **OpenAI o-series** (o1, o3, o4-mini):
  Uses ``reasoning_effort="high"`` (models already think internally).
- **Models that reason on their own** (GPT-5 and later, Gemini 3): nothing is
  sent; their depth is the effort level.
- **Fallback**: Injects a "think step by step" system-prompt instruction for
  models with no thinking of their own.

Usage::

    from bog_agents.middleware.thinking import ThinkingMiddleware

    agent = create_agent(
        model="claude-sonnet-5-6",
        middleware=[ThinkingMiddleware(enabled=True)],
    )

Toggle at runtime via the ``/think`` CLI command::

    /think               # toggle on/off
    /think --budget 5000 # enable with custom token budget
    /think off           # disable

The middleware exposes a ``set_thinking(enabled, budget_tokens)`` method
that the CLI can call after creation to change state mid-session.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from langchain.agents.middleware.types import (
    AgentMiddleware,
    ContextT,
    ModelRequest,
    ModelResponse,
    ResponseT,
)
from langchain_core.tools import BaseTool
from typing_extensions import TypedDict

from bog_agents.middleware._utils import append_to_system_message

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

# Default token budget for extended thinking
_DEFAULT_BUDGET = 8_000
_FALLBACK_PROMPT = (
    "Before answering, think through this step-by-step in a <thinking> block. "
    "Reason carefully about the problem, consider edge cases, and only then "
    "provide your final answer."
)


# ---------------------------------------------------------------------------
# Provider detection
# ---------------------------------------------------------------------------


def _detect_provider(model_name: str) -> str:
    """Detect the AI provider from a model name string.

    Args:
        model_name: Model identifier string.

    Returns:
        Provider tag: 'anthropic', 'google', 'openai', or 'unknown'.
    """
    name = model_name.lower()
    # Match Anthropic Claude first and by substring so cross-region Bedrock
    # inference-profile ids classify correctly: `us.anthropic.claude-opus-4-7`,
    # `eu.anthropic.claude-*`, `apac.anthropic.claude-*`, and the bare
    # `anthropic.claude-*` / `claude-*` forms all map to 'anthropic'. The
    # `startswith("claude")` check used previously returned 'unknown' for the
    # prefixed Bedrock ids, silently disabling native thinking for those users.
    if "claude" in name:
        return "anthropic"
    # Gemini and OpenAI stay prefix-anchored: substring matches on short tokens
    # like `o1`/`o3` are collision-prone (they appear inside unrelated ids).
    if name.startswith(("gemini", "models/gemini")):
        return "google"
    if name.startswith(("gpt-", "o1", "o3", "o4", "chatgpt")):
        return "openai"
    return "unknown"


ThinkingMode = Literal["adaptive", "budget", "effort", "builtin", "none"]
"""How thinking is switched on for a model.

- `adaptive`: `thinking={"type": "adaptive"}` (Claude 4.6 and later).
- `budget`: a token budget (earlier Claude, Gemini 2.5).
- `effort`: `reasoning_effort="high"` (OpenAI o-series).
- `builtin`: the model reasons on its own and takes no switch from here.
- `none`: no thinking of its own; the chain-of-thought prompt is used.
"""

_ADAPTIVE_THINKING: dict[str, Any] = {"type": "adaptive", "display": "summarized"}
"""What an adaptive-thinking Claude is sent.

`display` is `summarized` because from Opus 4.7 on the default is `omitted`,
which returns empty thinking blocks: a user who turned thinking on would see
nothing. Kept identical to what the CLI's effort setting sends for the same
models, so the two never disagree on a request that carries both.
"""

_CLAUDE_VERSION_RE = re.compile(r"claude-(opus|sonnet|haiku|fable|mythos)-(\d+)(?:-(\d{1,2})(?!\d))?")
"""Family and version of a Claude 4-or-later id; a date suffix is not a minor version."""

_OPENAI_GPT_VERSION_RE = re.compile(r"^gpt-(\d+)")


def _claude_thinking_mode(name: str) -> ThinkingMode:
    """Return how a Claude model takes thinking.

    Checked against the Anthropic API on 2026-12-31: Opus 4.8 answers a token
    budget with `"thinking.type.enabled" is not supported for this model`, and
    Opus 4.5 answers adaptive thinking with `adaptive thinking is not
    supported on this model`.
    """
    if "claude-3-7" in name or "claude-3.7" in name:
        return "budget"
    match = _CLAUDE_VERSION_RE.search(name)
    if match is None:
        return "none"
    family = match.group(1)
    version = (int(match.group(2)), int(match.group(3) or 0))
    if family in {"fable", "mythos"}:
        return "adaptive"
    if family == "haiku":
        # Haiku 4.5 takes a budget; Haiku 5.5 is adaptive.
        if version >= (5, 0):
            return "adaptive"
        return "budget" if version >= (4, 5) else "none"
    if version >= (4, 6):
        return "adaptive"
    return "budget" if version >= (4, 0) else "none"


def _thinking_mode(model_name: str) -> ThinkingMode:
    """Return how thinking is switched on for `model_name`.

    Args:
        model_name: Model identifier string, with or without a Bedrock prefix.

    Returns:
        The mode; `none` for a model with no thinking of its own.
    """
    name = model_name.lower()
    provider = _detect_provider(name)
    if provider == "anthropic":
        return _claude_thinking_mode(name)
    if provider == "google":
        bare = name.removeprefix("models/")
        if bare.startswith(("gemini-2.5", "gemini-2-5")):
            return "budget"
        return "builtin" if bare.startswith("gemini-3") else "none"
    if provider == "openai":
        # OpenAI o-series think internally (we just set reasoning_effort).
        if name.startswith(("o1", "o3", "o4")):
            return "effort"
        match = _OPENAI_GPT_VERSION_RE.match(name)
        # GPT-5 and later are reasoning models; telling one to "think step by
        # step in a <thinking> block" only adds tokens.
        return "builtin" if match and int(match.group(1)) >= 5 else "none"
    return "none"


def _model_supports_native_thinking(model_name: str) -> bool:
    """Return True if the model has thinking of its own.

    Args:
        model_name: Model identifier string.

    Returns:
        False only for a model that gets the chain-of-thought prompt instead.
    """
    return _thinking_mode(model_name) != "none"


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


__all__ = [
    "ThinkingConfig",
    "ThinkingMiddleware",
    "ThinkingState",
]


@dataclass
class ThinkingConfig:
    """Configuration for extended thinking.

    Attributes:
        enabled: Whether extended thinking is active.
        budget_tokens: Token budget for thinking (Anthropic/Gemini).
    """

    enabled: bool = False
    budget_tokens: int = _DEFAULT_BUDGET


# ---------------------------------------------------------------------------
# LangGraph state
# ---------------------------------------------------------------------------


class ThinkingState(TypedDict):
    """LangGraph state for the thinking middleware."""


# ---------------------------------------------------------------------------
# Middleware
# ---------------------------------------------------------------------------


class ThinkingMiddleware(AgentMiddleware[ThinkingState, ContextT, ResponseT]):
    """Enable extended thinking / deep reasoning on the active model.

    When enabled, this middleware injects the appropriate thinking parameters
    for the model's provider: native API parameters where supported, or a
    chain-of-thought system-prompt injection as fallback.

    Args:
        enabled: Start with thinking enabled.
        budget_tokens: Token budget for thinking steps (default 8 000).
        fallback_prompt: Custom chain-of-thought instruction for models that
            don't support native thinking APIs.
    """

    state_schema = ThinkingState

    def __init__(
        self,
        *,
        enabled: bool = False,
        budget_tokens: int = _DEFAULT_BUDGET,
        fallback_prompt: str = _FALLBACK_PROMPT,
    ) -> None:
        self._config = ThinkingConfig(enabled=enabled, budget_tokens=budget_tokens)
        self._fallback_prompt = fallback_prompt
        self._tools: list[BaseTool] = []

    # ------------------------------------------------------------------
    # Public API (called by /think CLI command)
    # ------------------------------------------------------------------

    def set_thinking(self, enabled: bool, *, budget_tokens: int | None = None) -> None:
        """Enable or disable extended thinking, optionally updating the budget.

        Args:
            enabled: Whether to enable thinking.
            budget_tokens: New token budget (if provided).
        """
        self._config.enabled = enabled
        if budget_tokens is not None:
            self._config.budget_tokens = max(1_000, budget_tokens)

    def toggle(self) -> bool:
        """Toggle thinking on/off.

        Returns:
            The new enabled state.
        """
        self._config.enabled = not self._config.enabled
        return self._config.enabled

    @property
    def is_enabled(self) -> bool:
        """Return True if thinking is currently enabled."""
        return self._config.enabled

    @property
    def budget_tokens(self) -> int:
        """Return the current token budget."""
        return self._config.budget_tokens

    # Computed on each access; nothing assigns `tools` on a middleware.
    @property
    def tools(self) -> list[BaseTool]:  # ty: ignore[incompatible-property-override]
        """No tools exposed — thinking is controlled via middleware config."""
        return self._tools

    # ------------------------------------------------------------------
    # Runtime-context overrides (v6 CLI-1)
    # ------------------------------------------------------------------

    def _effective_config(self, request: ModelRequest) -> tuple[bool, int]:
        """Resolve the thinking state for this call.

        The CLI's agent runs in a separate LangGraph server process, so a
        `/think on` toggle cannot reach this instance's `set_thinking`. The
        TUI instead carries the session's choice in the per-turn runtime
        context (`CLIContext.thinking_enabled` / `thinking_budget_tokens`);
        when present it outranks the constructor defaults. Any other consumer
        that sets the same keys on `runtime.context` gets the same override.

        Args:
            request: Current model request.

        Returns:
            `(enabled, budget_tokens)` for this call.
        """
        enabled = self._config.enabled
        budget = self._config.budget_tokens
        runtime = getattr(request, "runtime", None)
        ctx = getattr(runtime, "context", None)
        if ctx is None:
            return enabled, budget
        if isinstance(ctx, Mapping):
            ctx_enabled = ctx.get("thinking_enabled")
            ctx_budget = ctx.get("thinking_budget_tokens")
        else:
            ctx_enabled = getattr(ctx, "thinking_enabled", None)
            ctx_budget = getattr(ctx, "thinking_budget_tokens", None)
        if ctx_enabled is not None:
            enabled = bool(ctx_enabled)
        if isinstance(ctx_budget, int) and not isinstance(ctx_budget, bool) and ctx_budget > 0:
            budget = max(1_000, ctx_budget)
        return enabled, budget

    # ------------------------------------------------------------------
    # Model binding helpers
    # ------------------------------------------------------------------

    def _bind_thinking_params(self, model: Any, model_name: str, budget_tokens: int | None = None) -> Any:
        """Bind thinking parameters to a LangChain chat model.

        Args:
            model: LangChain chat model instance.
            model_name: Model name string for provider detection.
            budget_tokens: Budget for this call; defaults to the configured one.

        Returns:
            Model with thinking parameters bound, or original model.
        """
        provider = _detect_provider(model_name)
        mode = _thinking_mode(model_name)
        budget = budget_tokens or self._config.budget_tokens

        try:
            if mode == "adaptive":
                return model.bind(thinking=dict(_ADAPTIVE_THINKING))
            if mode == "budget" and provider == "anthropic":
                return model.bind(thinking={"type": "enabled", "budget_tokens": budget})
            if mode == "budget" and provider == "google":
                return model.bind(generation_config={"thinking_config": {"thinking_budget": budget, "include_thoughts": True}})
            if mode == "effort":
                # o-series models use reasoning_effort
                return model.bind(reasoning_effort="high")
        except Exception as exc:
            logger.debug("Failed to bind thinking params to model: %s", exc)
        # `builtin`: the model reasons without a switch from here.
        return model

    def _get_model_name(self, request: ModelRequest) -> str:
        """Extract the model name from a ModelRequest.

        Args:
            request: The model request object.

        Returns:
            Model name string, or empty string if not found.
        """
        # request.model is a BaseChatModel instance, not a string; resolve its
        # provider:model identifier via the SDK helper. Fall back to any string
        # attribute for stub models used in tests.
        model = getattr(request, "model", None)
        if model is not None and not isinstance(model, str):
            from bog_agents._models import get_model_identifier

            try:
                identifier = get_model_identifier(model)
            except Exception:
                identifier = None
            if identifier:
                return identifier
        for attr in ("model_name", "model", "_model_name"):
            val = getattr(request, attr, None)
            if isinstance(val, str):
                return val
        return ""

    # ------------------------------------------------------------------
    # Middleware hooks
    # ------------------------------------------------------------------

    def wrap_model_call(
        self,
        request: ModelRequest,
        call_next: Callable[[ModelRequest], ModelResponse],
    ) -> ModelResponse:
        """Apply thinking configuration for sync model calls.

        Args:
            request: Current model request.
            call_next: Next middleware or model call.

        Returns:
            Model response.
        """
        enabled, budget = self._effective_config(request)
        if not enabled:
            return call_next(request)

        model_name = self._get_model_name(request)

        if _model_supports_native_thinking(model_name):
            # Attempt to bind native thinking params to the model in the request
            if getattr(request, "model", None) is not None:
                request = request.override(model=self._bind_thinking_params(request.model, model_name, budget))
        else:
            # Fallback: chain-of-thought system prompt injection
            request = request.override(system_message=append_to_system_message(request.system_message, self._fallback_prompt))

        return call_next(request)

    async def awrap_model_call(
        self,
        request: ModelRequest,
        call_next: Callable[[ModelRequest], ModelResponse],
    ) -> ModelResponse:
        """Apply thinking configuration for async model calls.

        Args:
            request: Current model request.
            call_next: Next middleware or model call.

        Returns:
            Model response.
        """
        enabled, budget = self._effective_config(request)
        if not enabled:
            return await call_next(request)

        model_name = self._get_model_name(request)

        if _model_supports_native_thinking(model_name):
            if getattr(request, "model", None) is not None:
                request = request.override(model=self._bind_thinking_params(request.model, model_name, budget))
        else:
            request = request.override(system_message=append_to_system_message(request.system_message, self._fallback_prompt))

        return await call_next(request)
