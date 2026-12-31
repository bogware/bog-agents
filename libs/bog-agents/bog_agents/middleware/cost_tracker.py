"""Middleware for token cost tracking, display, and budget management.

Feature #34: Cost tracking and display — track and expose token usage costs.
Feature #36: Context usage display — show how much context window is used.
Feature #47: Cost budget mode — set dollar limits and optimize within them.
Feature #8: Effort/thinking levels — control reasoning depth.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from langchain.agents.middleware.types import (
    AgentMiddleware,
    ContextT,
    ModelRequest,
    ModelResponse,
    ResponseT,
)
from langchain.tools import ToolRuntime
from langchain_core.tools import BaseTool, StructuredTool
from typing_extensions import TypedDict

logger = logging.getLogger(__name__)

BUDGET_REACHED = "budget_reached"
"""`type` of the LangGraph interrupt payload raised when `budget_usd` is hit (ROADMAP #51)."""

BudgetMode = Literal["interrupt", "raise", "warn"]
"""What `CostTrackerMiddleware` does when the budget is exceeded before a model call."""


def parse_budget_resume(value: object) -> float | None:
    """Extract a new budget from a `budget_reached` interrupt resume value.

    Accepts `{"budget_usd": N}` (optionally with `"type": "raise_budget"`), a
    bare number, or a numeric string such as `"12"` / `"$3.50"`. Anything else
    — including a non-positive number — yields `None`, which the middleware
    treats as "not raised" and pauses again.

    Args:
        value: The raw value returned by `interrupt()`.

    Returns:
        The new budget in USD, or `None`.
    """
    if isinstance(value, Mapping):
        value = value.get("budget_usd")
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if value > 0 else None
    if isinstance(value, str):
        try:
            parsed = float(value.strip().lstrip("$").replace(",", ""))
        except ValueError:
            return None
        return parsed if parsed > 0 else None
    return None


@dataclass(frozen=True, slots=True)
class ModelPrice:
    """List price of one model, in dollars per million tokens.

    Attributes:
        input: Prompt tokens that were neither read from nor written to a cache.
        output: Generated tokens.
        cache_read: Prompt tokens served from the provider's cache; `None` means the input price.
        cache_write: Prompt tokens written to the cache; `None` means the input price.
        long_prompt_over: Prompt size (all prompt tokens, cached ones included) above which
            the provider bills the whole request at `long_prompt`.
        long_prompt: The rates for such a request.
    """

    input: float
    output: float
    cache_read: float | None = None
    cache_write: float | None = None
    long_prompt_over: int | None = None
    long_prompt: ModelPrice | None = None

    def rates_for(self, prompt_tokens: int) -> ModelPrice:
        """The rates one request of `prompt_tokens` prompt tokens is billed at."""
        if self.long_prompt is not None and self.long_prompt_over is not None and prompt_tokens > self.long_prompt_over:
            return self.long_prompt
        return self

    def cost_usd(self, *, input_tokens: int, output_tokens: int, cache_read: int = 0, cache_write: int = 0) -> float:
        """Dollars for these token counts at this row's own rates (no long-prompt switch)."""
        read = self.input if self.cache_read is None else self.cache_read
        write = self.input if self.cache_write is None else self.cache_write
        return (input_tokens * self.input + cache_read * read + cache_write * write + output_tokens * self.output) / 1_000_000


def _claude(
    input_price: float, output_price: float, cache_read: float, *, long_prompt_over: int | None = None, long_prompt: ModelPrice | None = None
) -> ModelPrice:
    """An Anthropic row: a five-minute cache write is 1.25x the input price on every model."""
    return ModelPrice(input_price, output_price, cache_read, input_price * 1.25, long_prompt_over, long_prompt)


def _openai(
    input_price: float, output_price: float, cached: float | None = None, *, long_prompt: tuple[float, float, float | None] | None = None
) -> ModelPrice:
    """An OpenAI row: cached input is discounted, a cache write is not charged extra."""
    tier = None if long_prompt is None else ModelPrice(long_prompt[0], long_prompt[1], long_prompt[2])
    return ModelPrice(input_price, output_price, cached, None, _OPENAI_LONG_PROMPT if tier else None, tier)


_OPENAI_LONG_PROMPT = 272_000
"""OpenAI bills a request with more input tokens than this at the model's long-context rates."""

PRICES_AS_OF = "2026-12-31"
"""When the Anthropic, OpenAI and marked Google rows below were last read from the providers' price pages."""

# List prices per 1M tokens. Keys are *normalized base ids* (see
# `_normalize_model_for_pricing`) so a full spec such as `anthropic:claude-opus-4-6`,
# a Bedrock id `us.anthropic.claude-opus-4-6-v1:0`, or a dated
# `claude-opus-4-6-20250101` all resolve to the same row. Longest key wins on a
# prefix match, so `claude-opus` can't shadow `claude-opus-4-6`.
#
# Sources (read on `PRICES_AS_OF`): platform.claude.com/docs/en/about-claude/pricing,
# developers.openai.com/api/docs/pricing, ai.google.dev/gemini-api/docs/pricing.
# Rows marked "unverified" were not on those pages that day and keep their earlier value.
_CLAUDE_HAIKU_5_5 = _claude(0.10, 0.50, 0.01, long_prompt_over=100_000, long_prompt=_claude(0.50, 2.50, 0.05))
_CLAUDE_SONNET_5_6 = _claude(2.0, 10.0, 0.10)
_CLAUDE_OPUS_5_6 = _claude(4.0, 20.0, 0.20)
_CLAUDE_FABLE_5_2 = _claude(8.0, 40.0, 0.20)

_MODEL_PRICES: dict[str, ModelPrice] = {
    # Anthropic
    "claude-haiku-4-5": _claude(1.0, 5.0, 0.10),
    "claude-haiku-5-5": _CLAUDE_HAIKU_5_5,
    "claude-sonnet-4": _claude(3.0, 15.0, 0.30),
    "claude-sonnet-4-5": _claude(3.0, 15.0, 0.30),
    "claude-sonnet-4-6": _claude(3.0, 15.0, 0.30),
    "claude-sonnet-5": _claude(2.0, 10.0, 0.20),
    "claude-sonnet-5-5": _claude(2.0, 10.0, 0.10),
    "claude-sonnet-5-6": _CLAUDE_SONNET_5_6,
    "claude-opus-4": _claude(15.0, 75.0, 1.50),
    "claude-opus-4-1": _claude(15.0, 75.0, 1.50),
    "claude-opus-4-5": _claude(5.0, 25.0, 0.50),
    "claude-opus-4-6": _claude(5.0, 25.0, 0.50),
    "claude-opus-4-7": _claude(5.0, 25.0, 0.50),
    "claude-opus-4-8": _claude(5.0, 25.0, 0.50),
    "claude-opus-5": _claude(5.0, 25.0, 0.50),
    "claude-opus-5-5": _claude(4.0, 20.0, 0.20),
    "claude-opus-5-6": _CLAUDE_OPUS_5_6,
    "claude-fable-5": _claude(10.0, 50.0, 1.0),
    "claude-fable-5-1": _claude(10.0, 50.0, 0.25),
    "claude-fable-5-2": _CLAUDE_FABLE_5_2,
    "claude-mythos-5": _claude(10.0, 50.0, 1.0),
    "claude-mythos-5-1": _claude(10.0, 50.0, 0.25),
    "claude-mythos-5-2": _CLAUDE_FABLE_5_2,
    # Family fallbacks (shorter keys, matched only when a specific row doesn't):
    # a model newer than this table is priced like the newest one known.
    "claude-haiku": _CLAUDE_HAIKU_5_5,
    "claude-sonnet": _CLAUDE_SONNET_5_6,
    "claude-opus": _CLAUDE_OPUS_5_6,
    "claude-fable": _CLAUDE_FABLE_5_2,
    "claude-mythos": _CLAUDE_FABLE_5_2,
    # OpenAI
    "gpt-6.3-astra": _openai(8.0, 40.0, 0.40, long_prompt=(16.0, 60.0, 0.80)),
    "gpt-6.2-astra": _openai(8.0, 40.0, 0.40, long_prompt=(16.0, 60.0, 0.80)),
    "gpt-6.2-sol": _openai(2.0, 10.0, 0.10, long_prompt=(4.0, 15.0, 0.20)),
    "gpt-6.1-sol": _openai(2.0, 10.0, 0.10, long_prompt=(4.0, 15.0, 0.20)),
    "gpt-6.1-terra": _openai(1.0, 5.0, 0.05, long_prompt=(2.0, 7.50, 0.10)),
    "gpt-6-astra": _openai(10.0, 50.0, 1.0, long_prompt=(20.0, 75.0, 2.0)),
    "gpt-6-sol": _openai(2.0, 10.0, 0.20, long_prompt=(4.0, 15.0, 0.40)),
    "gpt-6-luna": _openai(0.10, 0.50, 0.01, long_prompt=(0.20, 0.75, 0.02)),
    "gpt-5.6-sol": _openai(5.0, 30.0, 0.50, long_prompt=(10.0, 45.0, 1.0)),
    "gpt-5.6-terra": _openai(2.0, 12.0, 0.20, long_prompt=(4.0, 18.0, 0.40)),
    "gpt-5.6-luna": _openai(0.20, 1.20, 0.02, long_prompt=(0.40, 1.80, 0.04)),
    "gpt-5.5-pro": _openai(30.0, 180.0, long_prompt=(60.0, 270.0, None)),
    "gpt-5.5": _openai(5.0, 30.0, 0.50, long_prompt=(10.0, 45.0, 1.0)),
    "gpt-5.4-pro": _openai(30.0, 180.0, long_prompt=(60.0, 270.0, None)),
    "gpt-5.4-mini": _openai(0.75, 4.50, 0.075),
    "gpt-5.4-nano": _openai(0.20, 1.25, 0.02),
    "gpt-5.4": _openai(2.50, 15.0, 0.25, long_prompt=(5.0, 22.50, 0.50)),
    "gpt-5.3-codex": _openai(1.75, 14.0, 0.175),
    "gpt-5.2-pro": _openai(21.0, 168.0),
    "gpt-5.2": _openai(1.75, 14.0, 0.175),
    "gpt-5.1": _openai(1.25, 10.0, 0.125),
    "gpt-5": _openai(1.25, 10.0, 0.125),  # unverified: no longer on the page; priced like gpt-5.1
    "gpt-4.1-mini": _openai(0.40, 1.60, 0.10),
    "gpt-4.1": _openai(2.0, 8.0, 0.50),
    "gpt-4o-mini": _openai(0.15, 0.60, 0.075),
    "gpt-4o": _openai(2.50, 10.0, 1.25),
    "o4-mini": ModelPrice(1.10, 4.40),  # unverified
    "o3": ModelPrice(10.0, 40.0),  # unverified
    # Google
    "gemini-3.8-flash": ModelPrice(1.50, 7.50, 0.15),  # the rate from 2027-01-01
    "gemini-3.6-flash": ModelPrice(1.50, 7.50, 0.15),  # the rate from 2027-01-01
    "gemini-3.5-flash-lite": ModelPrice(0.30, 2.50, 0.03),
    "gemini-3.1-flash-lite": ModelPrice(0.25, 1.50, 0.025),
    "gemini-3.1-pro": ModelPrice(2.0, 12.0, 0.20, None, 200_000, ModelPrice(4.0, 18.0, 0.40)),
    "gemini-2.5-pro": ModelPrice(1.25, 10.0),  # unverified
    "gemini-3-flash": ModelPrice(0.15, 0.60),  # unverified
    "gemini-3-pro": ModelPrice(2.50, 15.0),  # unverified
    # DeepSeek, unverified
    "deepseek-r1": ModelPrice(0.55, 2.19),
    "deepseek-v3": ModelPrice(0.27, 1.10),
}

_MODEL_COSTS: dict[str, tuple[float, float]] = {key: (price.input, price.output) for key, price in _MODEL_PRICES.items()}
"""`(input, output)` view of `_MODEL_PRICES`, kept for callers that only need the base rates."""

# Cost assumed for a model we can't price. The normalized lookup resolves the
# common prefixed/suffixed ids now, so this default is hit far less often than
# under the old exact-match scheme that mis-billed 3-5x on Opus/Bedrock (CTX-3).
_DEFAULT_MODEL_COST: tuple[float, float] = (5.0, 15.0)

# Provider/route prefixes stripped before matching: `anthropic:`, `openai:`,
# `bedrock:`, `openrouter/`, `us.anthropic.`, `eu.meta.`, `us-gov.amazon.`, …
_PROVIDER_PREFIX_RE = re.compile(r"^(?:[a-z0-9-]+[:/])+")
_BEDROCK_REGION_RE = re.compile(r"^(?:us|eu|apac|us-gov|ap|ca|sa)[.-](?:anthropic|meta|amazon|cohere|mistral|ai21)\.")
_VENDOR_DOT_RE = re.compile(r"^(?:anthropic|meta|amazon|cohere|mistral|ai21|google)\.")
_BEDROCK_VERSION_RE = re.compile(r"[-:]v\d+(?::\d+)?$")
_DATE_SUFFIX_RE = re.compile(r"-\d{6,8}$")
_VERSION_CONTINUES_RE = re.compile(r"-\d{1,2}(?!\d)")
_PRICED_KEYS_BY_LEN: list[str] = sorted(_MODEL_PRICES, key=len, reverse=True)


def _normalize_model_for_pricing(name: str) -> str:
    """Reduce a full model spec to a base id for pricing lookup.

    Handles the id shapes CTX-3 broke on: provider prefixes (`anthropic:`,
    `openrouter/`), Bedrock region+vendor prefixes and `-v1:0` version suffixes,
    and trailing date stamps. Best-effort and lossless-enough for pricing — it
    never raises.
    """
    if not name:
        return ""
    s = name.strip().lower()
    # Order matters: strip the Bedrock `-v1:0` version suffix FIRST, otherwise the
    # generic `word:`/`word/` provider-prefix rule greedily eats the `v1:` and
    # leaves just `0`. Then region+vendor prefix, then provider prefix, then date.
    s = _BEDROCK_VERSION_RE.sub("", s)
    s = _BEDROCK_REGION_RE.sub("", s)
    s = _PROVIDER_PREFIX_RE.sub("", s)
    s = _VENDOR_DOT_RE.sub("", s)
    s = _DATE_SUFFIX_RE.sub("", s)
    return s


def model_price(name: str) -> ModelPrice | None:
    """Return the full price row for `name`, or None when unpriced.

    Tries an exact normalized match, then the longest catalog key that is a
    prefix of (or contained in) the normalized id, so `claude-opus-4-6` beats
    the `claude-opus` family fallback. A model newer than the table is priced
    like the newest one of its family.
    """
    norm = _normalize_model_for_pricing(name)
    if not norm:
        return None
    if norm in _MODEL_PRICES:
        return _MODEL_PRICES[norm]
    for key in _PRICED_KEYS_BY_LEN:
        at = norm.find(key)
        if at < 0:
            continue
        # `claude-opus-4` must not price `claude-opus-4-9`: a version this table
        # does not know goes to its family row, not to an older model's.
        if key[-1].isdigit() and _VERSION_CONTINUES_RE.match(norm[at + len(key) :]):
            continue
        return _MODEL_PRICES[key]
    return None


def price_for_model(name: str) -> tuple[float, float] | None:
    """Return (input, output) $/1M tokens for `name`, or None when unpriced.

    These are the base rates: no cache discount and no long-prompt rate. To
    price tokens that were actually used, call `request_cost_usd`.
    """
    price = model_price(name)
    return None if price is None else (price.input, price.output)


def split_usage(usage: Mapping[str, Any]) -> tuple[int, int, int, int]:
    """Split a LangChain `usage_metadata` dict into `(uncached_input, output, cache_read, cache_write)`.

    `input_tokens` there counts every prompt token, the cached ones included, so
    the cached share is taken out; a provider that reports them separately
    (cached tokens exceeding `input_tokens`) is left as it is. A dict with only
    `total_tokens` is treated as all input.
    """
    details = usage.get("input_token_details") or {}
    cache_read = int(details.get("cache_read") or 0)
    cache_write = int(details.get("cache_creation") or details.get("cache_write") or 0)
    input_tokens = int(usage.get("input_tokens") or 0)
    output_tokens = int(usage.get("output_tokens") or 0)
    if not (input_tokens or output_tokens):
        input_tokens = int(usage.get("total_tokens") or 0)
    return _uncached(input_tokens, cache_read, cache_write), output_tokens, cache_read, cache_write


def request_cost_usd(name: str, *, input_tokens: int, output_tokens: int, cache_read: int = 0, cache_write: int = 0) -> float | None:
    """Price one model request, or return None when `name` has no price.

    Cache reads and writes are billed at their own rates, and a request whose
    prompt is over the model's long-prompt threshold is billed entirely at the
    long-prompt rates, as the providers do.

    Args:
        name: Model spec in any of the shapes `price_for_model` accepts.
        input_tokens: Prompt tokens that were neither read from nor written to a cache.
        output_tokens: Generated tokens.
        cache_read: Prompt tokens served from the provider's cache.
        cache_write: Prompt tokens written to the provider's cache.

    Returns:
        Dollars at list price, or None for an unpriced model.
    """
    price = model_price(name)
    if price is None:
        return None
    rates = price.rates_for(input_tokens + cache_read + cache_write)
    return rates.cost_usd(input_tokens=input_tokens, output_tokens=output_tokens, cache_read=cache_read, cache_write=cache_write)


def usage_cost_usd(name: str, usage: Mapping[str, Any]) -> float | None:
    """Price one request from its LangChain `usage_metadata`; None when `name` has no price."""
    uncached, output_tokens, cache_read, cache_write = split_usage(usage)
    return request_cost_usd(name, input_tokens=uncached, output_tokens=output_tokens, cache_read=cache_read, cache_write=cache_write)


def _uncached(input_tokens: int, cache_read: int, cache_write: int) -> int:
    """Prompt tokens billed at the input rate, given a total that includes the cached ones."""
    cached = cache_read + cache_write
    return input_tokens - cached if input_tokens >= cached else input_tokens


def _long_prompt_surcharge(name: str, input_tokens: int, output_tokens: int, cache_read: int, cache_write: int) -> float:
    """Dollars one request costs above the base rates because its prompt was over the long-prompt threshold."""
    price = model_price(name)
    if price is None or price.long_prompt is None:
        return 0.0
    uncached = _uncached(input_tokens, cache_read, cache_write)
    rates = price.rates_for(uncached + cache_read + cache_write)
    if rates is price:
        return 0.0
    counts = {"input_tokens": uncached, "output_tokens": output_tokens, "cache_read": cache_read, "cache_write": cache_write}
    return rates.cost_usd(**counts) - price.cost_usd(**counts)


# Default context window sizes.
#
# Curated fallback only — :func:`_resolve_context_window` consults the
# installed LangChain provider package's ``_PROFILES`` first via
# :func:`bog_agents.middleware.adaptive_context.detect_context_window`,
# so new 1M+ models do not require an entry here. Keep the table
# short and update only when a model is missing upstream.
_CONTEXT_WINDOWS: dict[str, int] = {
    # Anthropic — 1M tier with Opus 4.7
    "claude-opus-4-7": 1_000_000,
    "claude-sonnet-4-6": 200_000,
    "claude-opus-4-6": 200_000,
    "claude-haiku-4-5": 200_000,
    # OpenAI
    "gpt-5": 1_000_000,
    "gpt-4o": 128_000,
    "gpt-4o-mini": 128_000,
    "o3": 200_000,
    "o4-mini": 200_000,
    # Google
    "gemini-2.5-pro": 1_000_000,
    "gemini-3-flash": 1_000_000,
    "gemini-3-pro": 1_000_000,
}

# Effort level configurations
EFFORT_LEVELS: dict[str, dict[str, Any]] = {
    "low": {
        "description": "Quick responses, minimal reasoning",
        "max_tokens": 1024,
        "temperature": 0.3,
    },
    "medium": {
        "description": "Balanced reasoning and speed (default)",
        "max_tokens": 4096,
        "temperature": 0.5,
    },
    "high": {
        "description": "Thorough reasoning and analysis",
        "max_tokens": 8192,
        "temperature": 0.7,
    },
    "max": {
        "description": "Maximum reasoning depth, extended thinking",
        "max_tokens": 16384,
        "temperature": 1.0,
    },
}


__all__ = [
    "CostTracker",
    "CostTrackerMiddleware",
    "UsageSnapshot",
]


@dataclass
class UsageSnapshot:
    """Token usage snapshot at a point in time."""

    timestamp: float
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0


@dataclass
class CostTracker:
    """Tracks cumulative token usage and costs across a session.

    `input_tokens` counts every prompt token, the cached ones included (the
    LangChain `usage_metadata` convention); `cache_read_tokens` and
    `cache_write_tokens` say how many of them were cached, and are priced at
    their own rates.
    """

    model_name: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    total_requests: int = 0
    session_start: float = field(default_factory=time.time)
    budget_usd: float | None = None
    snapshots: list[UsageSnapshot] = field(default_factory=list)
    # P1-5: hard cap on the in-memory snapshot list. A long session
    # (hours, hundreds of turns) used to accumulate one record per
    # ``record_usage`` indefinitely — at ~250 bytes each the structure
    # alone tipped past 1MB on extended sessions. The current totals
    # live on the parent fields; the snapshot list is for fine-grained
    # charts, so capping it doesn't lose the headline numbers. Override
    # via ``max_snapshots`` if you need more granularity.
    max_snapshots: int = 1000
    # Dollars above the base rates for requests whose prompt was over the
    # model's long-prompt threshold. Billing decides that per request, so it is
    # added up as requests are recorded and cannot be derived from the totals.
    long_prompt_surcharge_usd: float = 0.0
    # Guards record_usage so token totals stay coherent under concurrent
    # turns (parallel-worktree, multi-agent). Held only across the integer
    # increments + snapshot append, never across model I/O.
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    @property
    def total_tokens(self) -> int:
        """Total tokens used."""
        return self.input_tokens + self.output_tokens

    @property
    def estimated_cost_usd(self) -> float:
        """Estimated cost in USD at list price, cache reads and writes at their own rates (CTX-3)."""
        price = model_price(self.model_name)
        if price is None:
            return (self.input_tokens * _DEFAULT_MODEL_COST[0] + self.output_tokens * _DEFAULT_MODEL_COST[1]) / 1_000_000
        uncached = _uncached(self.input_tokens, self.cache_read_tokens, self.cache_write_tokens)
        base = price.cost_usd(
            input_tokens=uncached,
            output_tokens=self.output_tokens,
            cache_read=self.cache_read_tokens,
            cache_write=self.cache_write_tokens,
        )
        return base + self.long_prompt_surcharge_usd

    @property
    def budget_remaining_usd(self) -> float | None:
        """Remaining budget in USD, or None if no budget set."""
        if self.budget_usd is None:
            return None
        return max(0, self.budget_usd - self.estimated_cost_usd)

    @property
    def budget_exceeded(self) -> bool:
        """Whether the cost budget has been exceeded."""
        if self.budget_usd is None:
            return False
        return self.estimated_cost_usd >= self.budget_usd

    @property
    def context_window_size(self) -> int:
        """Get the context window size for the current model.

        Routes through :func:`adaptive_context.detect_context_window`
        so live LangChain provider profiles win over the curated
        fallback. Without this routing, ``cost_tracker`` would silently
        cap a 1M-context model at the legacy 200K default and the
        in-session budget bar would lie about how much headroom is
        left.
        """
        from bog_agents.middleware.adaptive_context import detect_context_window

        # Pass our own dict as a last-resort hint by raising the
        # default to whatever the curated table has for this model
        # name, so callers still get the curated value when the
        # provider package isn't installed.
        fallback = _CONTEXT_WINDOWS.get(self.model_name, 200_000)
        return detect_context_window(self.model_name, default=fallback)

    def record_usage(
        self,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read: int = 0,
        cache_write: int = 0,
    ) -> None:
        """Record token usage from a model call.

        Args:
            input_tokens: Prompt tokens of the request, cached ones included.
            output_tokens: Output tokens generated.
            cache_read: How many of the prompt tokens were read from the cache.
            cache_write: How many of the prompt tokens were written to the cache.
        """
        surcharge = _long_prompt_surcharge(self.model_name, input_tokens, output_tokens, cache_read, cache_write)
        with self._lock:
            self.long_prompt_surcharge_usd += surcharge
            self.input_tokens += input_tokens
            self.output_tokens += output_tokens
            self.cache_read_tokens += cache_read
            self.cache_write_tokens += cache_write
            self.total_requests += 1
            self.snapshots.append(
                UsageSnapshot(
                    timestamp=time.time(),
                    input_tokens=self.input_tokens,
                    output_tokens=self.output_tokens,
                    cache_read_tokens=self.cache_read_tokens,
                    cache_write_tokens=self.cache_write_tokens,
                    total_tokens=self.total_tokens,
                    estimated_cost_usd=self.estimated_cost_usd,
                )
            )
            # P1-5: drop the oldest snapshots in bulk once the cap is
            # exceeded, so the slice happens at most once per N inserts.
            if len(self.snapshots) > self.max_snapshots:
                overflow = len(self.snapshots) - self.max_snapshots
                del self.snapshots[:overflow]

    def format_summary(self) -> str:
        """Format a human-readable cost summary.

        Returns:
            Formatted cost summary string.
        """
        elapsed = time.time() - self.session_start
        minutes = elapsed / 60

        lines = [
            "## Token Usage Summary",
            f"Model: {self.model_name}",
            f"Requests: {self.total_requests}",
            f"Session duration: {minutes:.1f} minutes",
            "",
            "### Tokens",
            f"  Input:  {self.input_tokens:>10,}",
            f"  Output: {self.output_tokens:>10,}",
            f"  Total:  {self.total_tokens:>10,}",
        ]

        if self.cache_read_tokens or self.cache_write_tokens:
            lines.extend(
                [
                    "",
                    "### Cache",
                    f"  Read:  {self.cache_read_tokens:>10,}",
                    f"  Write: {self.cache_write_tokens:>10,}",
                ]
            )

        lines.extend(
            [
                "",
                f"### Estimated Cost: ${self.estimated_cost_usd:.4f}",
            ]
        )

        if self.budget_usd is not None:
            remaining = self.budget_remaining_usd or 0
            pct = (self.estimated_cost_usd / self.budget_usd * 100) if self.budget_usd > 0 else 0
            lines.extend(
                [
                    f"Budget: ${self.budget_usd:.2f}",
                    f"Used: {pct:.1f}%",
                    f"Remaining: ${remaining:.4f}",
                ]
            )
            if self.budget_exceeded:
                lines.append("WARNING: Budget exceeded!")

        return "\n".join(lines)

    def format_context_usage(self, current_tokens: int = 0) -> str:
        """Format context window usage information.

        Args:
            current_tokens: Current tokens in the context window.

        Returns:
            Formatted context usage string.
        """
        window = self.context_window_size
        pct = (current_tokens / window * 100) if window > 0 else 0
        remaining = max(0, window - current_tokens)

        lines = [
            "## Context Window Usage",
            f"Model: {self.model_name}",
            f"Window size: {window:,} tokens",
            f"Current usage: {current_tokens:,} tokens ({pct:.1f}%)",
            f"Remaining: {remaining:,} tokens",
        ]

        if pct > 80:
            lines.append("WARNING: Context window is getting full. Consider using /compact.")
        elif pct > 60:
            lines.append("Note: Over 60% of context used. Auto-compaction may trigger soon.")

        return "\n".join(lines)


class CostTrackerState(TypedDict):
    """State for cost tracker middleware."""


class CostTrackerMiddleware(AgentMiddleware[CostTrackerState, ContextT, ResponseT]):
    """Middleware for tracking token costs, context usage, and budget enforcement.

    Provides tools for:
    - Viewing current token usage and costs (/cost, /tokens)
    - Viewing context window usage (/context)
    - Setting and enforcing cost budgets
    - Adjusting effort/thinking levels

    Args:
        model_name: Name of the model for cost estimation.
        budget_usd: Optional cost budget in USD.
        effort_level: Initial effort level (low/medium/high/max).
    """

    state_schema = CostTrackerState

    def __init__(
        self,
        *,
        model_name: str = "",
        budget_usd: float | None = None,
        effort_level: str = "medium",
        strict_budget: bool = True,
        on_budget: BudgetMode | None = None,
        interrupt_fn: Callable[[Any], Any] | None = None,
    ) -> None:
        """Create the middleware.

        Args:
            model_name: Model id used for pricing.
            budget_usd: Optional hard cap in USD; `None` is unlimited.
            effort_level: Initial effort level exposed through `set_effort`.
            strict_budget: Legacy switch: `False` means `on_budget="warn"`.
            on_budget: What happens when the cap is hit before a model call
                (ROADMAP #51). `"interrupt"` (default) pauses the graph with a
                `budget_reached` interrupt that only a raise-cap resume clears
                (see `parse_budget_resume`); outside a checkpointed graph it
                falls back to `"raise"`. `"raise"` ends the turn with
                `RuntimeError` (the pre-#51 behaviour); `"warn"` logs and
                continues.
            interrupt_fn: Injectable replacement for `langgraph.types.interrupt`
                (tests); resolved lazily when `None`.
        """
        self.tracker = CostTracker(model_name=model_name, budget_usd=budget_usd)
        self._effort_level = effort_level
        self._strict_budget = strict_budget
        self._on_budget: BudgetMode = on_budget if on_budget is not None else ("interrupt" if strict_budget else "warn")
        self._interrupt_fn = interrupt_fn
        self.tools = self._build_tools()

    def _build_tools(self) -> list[BaseTool]:
        """Build cost tracking tools."""
        middleware = self

        def show_cost(
            runtime: ToolRuntime[None, CostTrackerState],
        ) -> str:
            """Show current token usage and estimated costs for this session."""
            return middleware.tracker.format_summary()

        def show_context(
            runtime: ToolRuntime[None, CostTrackerState],
            current_tokens: int = 0,
        ) -> str:
            """Show context window usage. Pass current_tokens for accurate measurement."""
            return middleware.tracker.format_context_usage(current_tokens)

        def set_budget(
            runtime: ToolRuntime[None, CostTrackerState],
            budget_usd: float = 0,
        ) -> str:
            """Set a cost budget for this session in USD. Use 0 to remove budget."""
            if budget_usd <= 0:
                middleware.tracker.budget_usd = None
                return "Budget removed. No cost limit enforced."
            middleware.tracker.budget_usd = budget_usd
            return f"Budget set to ${budget_usd:.2f}. Current spend: ${middleware.tracker.estimated_cost_usd:.4f}"

        def set_effort(
            runtime: ToolRuntime[None, CostTrackerState],
            level: str = "medium",
        ) -> str:
            """Set the effort/thinking level: 'low', 'medium', 'high', or 'max'."""
            if level not in EFFORT_LEVELS:
                return f"Invalid effort level '{level}'. Use: {', '.join(EFFORT_LEVELS.keys())}"
            middleware._effort_level = level
            config = EFFORT_LEVELS[level]
            return f"Effort set to '{level}': {config['description']}"

        return [
            StructuredTool.from_function(name="show_cost", description="Show token usage and estimated costs.", func=show_cost),
            StructuredTool.from_function(name="show_context", description="Show context window usage.", func=show_context),
            StructuredTool.from_function(name="set_budget", description="Set a cost budget in USD.", func=set_budget),
            StructuredTool.from_function(name="set_effort", description="Set effort/thinking level.", func=set_effort),
        ]

    def wrap_model_call(
        self,
        request: ModelRequest,
        call_next: Callable[[ModelRequest], ModelResponse],
    ) -> ModelResponse:
        """Track token usage from model calls."""
        self._apply_context_budget(request)
        self._enforce_budget()

        response = call_next(request)
        self._record_usage_from_response(response)
        return response

    async def awrap_model_call(
        self,
        request: ModelRequest,
        call_next: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        """Async version of wrap_model_call."""
        self._apply_context_budget(request)
        self._enforce_budget()

        response = await call_next(request)
        self._record_usage_from_response(response)
        return response

    # ------------------------------------------------------------------ budget (#51)

    def _apply_context_budget(self, request: ModelRequest) -> None:
        """Honour a per-turn `budget_usd` carried on `runtime.context`.

        The CLI's agent lives in a separate server process, so `/cost budget N`
        cannot reach `set_budget` in-process; the TUI carries the choice on the
        per-turn context instead (the `ThinkingMiddleware` pattern). A value of
        `0` (or less) lifts the cap; `None` / absent keeps the current one.

        Args:
            request: The current model request.
        """
        runtime = getattr(request, "runtime", None)
        ctx = getattr(runtime, "context", None)
        if ctx is None:
            return
        value = ctx.get("budget_usd") if isinstance(ctx, Mapping) else getattr(ctx, "budget_usd", None)
        if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
            return
        self.tracker.budget_usd = float(value) if value > 0 else None

    def _budget_message(self) -> str:
        """Render the budget-exceeded message."""
        return (
            f"Cost budget exceeded: ${self.tracker.estimated_cost_usd:.4f} spent "
            f"of ${self.tracker.budget_usd or 0:.2f} budget. "
            f"Increase budget_usd or start a new session."
        )

    def budget_payload(self) -> dict[str, Any]:
        """Build the `budget_reached` interrupt payload for the current spend."""
        return {
            "type": BUDGET_REACHED,
            "spent_usd": round(self.tracker.estimated_cost_usd, 6),
            "budget_usd": self.tracker.budget_usd,
            "model": self.tracker.model_name,
            "message": self._budget_message(),
            "resume": "Resume with {'budget_usd': <new cap>} to raise the budget and continue; anything else pauses again.",
        }

    def _enforce_budget(self) -> None:
        """Gate the next model call on the budget (ROADMAP #51).

        Raises:
            RuntimeError: In `raise` mode, or in `interrupt` mode when no
                checkpointed graph is available to hold the pause.
        """
        if not self.tracker.budget_exceeded:
            return
        if self._on_budget == "warn":
            logger.warning(self._budget_message())
            return
        if self._on_budget == "raise":
            raise RuntimeError(self._budget_message())
        interrupt_fn = self._interrupt_fn
        if interrupt_fn is None:
            from langgraph.types import interrupt

            interrupt_fn = interrupt
        while self.tracker.budget_exceeded:
            try:
                resume = interrupt_fn(self.budget_payload())
            except RuntimeError as exc:
                # No checkpointer / not inside a graph: the pause has nowhere to
                # live, so fall back to the pre-#51 hard stop.
                raise RuntimeError(self._budget_message()) from exc
            new_cap = parse_budget_resume(resume)
            if new_cap is not None and new_cap > self.tracker.estimated_cost_usd:
                self.tracker.budget_usd = new_cap
                logger.info("Budget raised to $%.2f after a budget_reached pause", new_cap)

    def _record_usage_from_response(self, response: ModelResponse) -> None:
        """Record token usage from a ModelResponse.

        langchain's ``ModelResponse`` exposes ``.result`` (a list of messages),
        NOT ``.response_metadata``. Token usage lives on the AIMessage's
        standardized ``usage_metadata`` (``input_tokens``/``output_tokens`` plus
        ``input_token_details`` for cache), with a fallback to the raw
        ``response_metadata`` usage dict for providers that don't populate the
        standard field.
        """
        messages = getattr(response, "result", None)
        if not isinstance(messages, list):
            return
        ai = next(
            (m for m in reversed(messages) if getattr(m, "type", "") == "ai" or m.__class__.__name__ == "AIMessage"),
            None,
        )
        if ai is None:
            return

        usage = getattr(ai, "usage_metadata", None)
        if isinstance(usage, dict) and usage:
            details = usage.get("input_token_details") or {}
            self.tracker.record_usage(
                input_tokens=int(usage.get("input_tokens", 0) or 0),
                output_tokens=int(usage.get("output_tokens", 0) or 0),
                cache_read=int(details.get("cache_read", 0) or 0),
                cache_write=int(details.get("cache_creation", 0) or 0),
            )
            return

        # Fallback: raw provider response_metadata.
        metadata = getattr(ai, "response_metadata", {}) or {}
        raw = metadata.get("usage", {}) or metadata.get("token_usage", {})
        if raw:
            cache_read = int(raw.get("cache_read_input_tokens", 0) or 0)
            cache_write = int(raw.get("cache_creation_input_tokens", 0) or 0)
            # Anthropic's raw `input_tokens` leaves the cached tokens out; the
            # tracker counts them in, as `usage_metadata` does.
            self.tracker.record_usage(
                input_tokens=int(raw.get("input_tokens", 0) or raw.get("prompt_tokens", 0) or 0) + cache_read + cache_write,
                output_tokens=int(raw.get("output_tokens", 0) or raw.get("completion_tokens", 0) or 0),
                cache_read=cache_read,
                cache_write=cache_write,
            )
