"""What a local model runtime will actually serve, and how to fit the harness into it.

A hosted model's context window is a published constant. A local model's is
whatever the runtime was told to allocate, and it is usually far smaller than
the model's trained maximum: Ollama serves 4K to 32K by default depending on
VRAM, whatever the model card says. When the harness assumes otherwise the
runtime silently drops the head of the prompt (the system prompt and tool
instructions) and the model behaves erratically with no error anywhere.

This module is the pure core: parse what the runtime reports, resolve the
effective window, and decide how the harness should shrink to fit. The HTTP
call is injected, so everything here unit-tests without a server.
"""

from __future__ import annotations

import json
import logging
import socket
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, urlopen

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

logger = logging.getLogger(__name__)

DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"

IPV4_LOOPBACK = "127.0.0.1"

LOOPBACK_PROBE_SECONDS = 0.25
"""How long to wait for `127.0.0.1` to accept before leaving a `localhost` URL as written."""

_ipv4_loopback_ports: set[int] = set()
"""Ports already seen accepting on `127.0.0.1` in this process."""


def ipv4_loopback_url(url: str) -> str | None:
    """Spell a `localhost` URL with the IPv4 loopback address.

    Args:
        url: A base URL.

    Returns:
        The same URL with `127.0.0.1` for the host, or `None` when the URL is
        not plain `http` to exactly `localhost` (a certificate is issued to a
        name, so `https` is never rewritten; neither is a URL with credentials).
    """
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if (
        parts.scheme != "http"
        or (parts.hostname or "").lower() != "localhost"
        or "@" in parts.netloc
    ):
        return None
    netloc = IPV4_LOOPBACK if port is None else f"{IPV4_LOOPBACK}:{port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _ipv4_loopback_accepts(port: int) -> bool:
    """Whether something is listening on `127.0.0.1:<port>` right now."""
    try:
        socket.create_connection(
            (IPV4_LOOPBACK, port), timeout=LOOPBACK_PROBE_SECONDS
        ).close()
    except (
        Exception
    ):  # refused, timed out, sockets unavailable: all mean "leave the URL alone"
        return False
    return True


def prefer_ipv4_loopback(
    url: str, *, accepts: Callable[[int], bool] = _ipv4_loopback_accepts
) -> str:
    """Use `127.0.0.1` for a `localhost` server that answers there.

    `localhost` resolves to `::1` first on a dual-stack machine, and the local
    runtimes listen on IPv4 only. On Windows the refused IPv6 attempt takes two
    seconds before the IPv4 one is tried, and every new connection pays it:
    measured on one machine, a one-shot through an OpenAI-compatible server
    took 24 s with `localhost` and 8 s with `127.0.0.1`.

    The URL changes only after `127.0.0.1` has accepted a connection on that
    port, so a server that listens on IPv6 alone, or is not running yet, keeps
    the address the user wrote.

    Args:
        url: A base URL from config or the environment.
        accepts: Reports whether `127.0.0.1:<port>` accepts a connection.

    Returns:
        The URL to connect to.
    """
    candidate = ipv4_loopback_url(url)
    if candidate is None:
        return url
    port = urlsplit(candidate).port or 80
    if port not in _ipv4_loopback_ports:
        try:
            listening = accepts(port)
        except Exception:
            logger.debug("loopback probe failed for port %s", port, exc_info=True)
            listening = False
        if not listening:
            return url
        _ipv4_loopback_ports.add(port)
    return candidate


LEAN_PROFILE = "lean"

LEAN_WINDOW_MAX = 32_768
"""Windows at or below this get the `lean` harness profile unless the user chose one.

The default profile's fixed overhead (prompt plus tool schemas) is about 15K
tokens before any project instructions; at 32K that is half the window gone
before the first user message. `lean` costs roughly 8K.
"""

MEMORY_WINDOW_SHARE = 0.25
"""Largest share of a small window that injected instruction files may take."""

TOOL_RESULT_WINDOW_SHARE = 0.2
"""Largest share of the window a single tool result may take before it is saved to a file.

One long command output or file listing must not be able to fill the window:
a local runtime answers an over-long prompt by dropping its start, which is
the system prompt.
"""

DEFAULT_TOOL_RESULT_TOKENS = 20_000
"""The SDK's own tool-result limit (`FilesystemMiddleware(tool_token_limit_before_evict=...)`).

A budget at or above it changes nothing, so none is set: windows of 100K
tokens and more keep the default.
"""

MIN_USABLE_WINDOW = 16_384
"""Below this the lean harness and a memory budget leave under ~2K tokens to work in; say so loudly.

At exactly 16,384 the lean harness (about 8K) plus the memory budget (4K)
leaves roughly 4K for the conversation: workable for short tasks, no more.
"""

CHARS_PER_TOKEN = 4
"""Rough characters per token for prose and code, used to turn the memory token budget into characters."""


@dataclass(frozen=True, slots=True)
class OllamaModelInfo:
    """The parts of Ollama's `/api/show` answer that size a session.

    Attributes:
        serving_context: Tokens the server allocates when a request sets no
            `num_ctx` (newer servers report it; `None` on older ones).
        max_context: The model's trained maximum (`<arch>.context_length`).
        modelfile_num_ctx: `num_ctx` baked into the Modelfile, if any.
        capabilities: Reported capabilities, e.g. `("completion", "tools")`.
    """

    serving_context: int | None = None
    max_context: int | None = None
    modelfile_num_ctx: int | None = None
    capabilities: tuple[str, ...] = ()

    @property
    def supports_tools(self) -> bool | None:
        """Whether the model has a tool-calling template, or `None` when the server did not say."""
        if not self.capabilities:
            return None
        return "tools" in self.capabilities


@dataclass(frozen=True, slots=True)
class ContextWindow:
    """An effective context window and where the number came from.

    Attributes:
        tokens: The window in tokens.
        source: `num_ctx` (the request sets it), `modelfile`, `server-default`
            or `model-max`.
        max_context: The model's trained maximum, when known.
    """

    tokens: int
    source: str
    max_context: int | None = None


def _positive_int(value: object) -> int | None:
    """Return `value` as a positive int, or `None` for anything else (bools included)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
        return number if number > 0 else None
    return None


def parse_ollama_show(payload: Mapping[str, Any]) -> OllamaModelInfo:
    """Extract the sizing facts from an Ollama `/api/show` response.

    Args:
        payload: The decoded JSON body.

    Returns:
        The parsed info; every field is `None` / empty when the server did
        not report it.
    """
    model_info = payload.get("model_info")
    max_context: int | None = None
    if isinstance(model_info, dict):
        arch = model_info.get("general.architecture")
        if isinstance(arch, str):
            max_context = _positive_int(model_info.get(f"{arch}.context_length"))
        if max_context is None:
            # Unknown architecture key: any `*.context_length` entry will do.
            for key, value in model_info.items():
                if isinstance(key, str) and key.endswith(".context_length"):
                    max_context = _positive_int(value)
                    if max_context is not None:
                        break

    modelfile_num_ctx: int | None = None
    parameters = payload.get("parameters")
    if isinstance(parameters, str):
        for line in parameters.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == "num_ctx":
                modelfile_num_ctx = _positive_int(parts[-1])

    capabilities = payload.get("capabilities")
    return OllamaModelInfo(
        serving_context=_positive_int(payload.get("serving_context_length")),
        max_context=max_context,
        modelfile_num_ctx=modelfile_num_ctx,
        capabilities=tuple(str(item) for item in capabilities)
        if isinstance(capabilities, list)
        else (),
    )


def fetch_ollama_show(
    model: str,
    base_url: str | None = None,
    *,
    timeout: float = 2.0,
    opener: Callable[..., Any] = urlopen,
) -> OllamaModelInfo | None:
    """Ask an Ollama server about one model.

    Args:
        model: The model tag, e.g. `qwen3-coder:30b`.
        base_url: Server URL. Defaults to the local daemon.
        timeout: Seconds to wait. Discovery must never hold a session up.
        opener: `urlopen`-compatible callable (injected in tests).

    Returns:
        The parsed info, or `None` when the server is unreachable, does not
        know the model, or answered with something unexpected.
    """
    url = f"{(base_url or DEFAULT_OLLAMA_URL).rstrip('/')}/api/show"
    request = Request(
        url,
        data=json.dumps({"model": model}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with opener(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (
        Exception
    ):  # unreachable server, 404 for an unknown model, bad JSON: all mean "unknown"
        logger.debug("Ollama /api/show failed for %s at %s", model, url, exc_info=True)
        return None
    if not isinstance(payload, dict):
        return None
    return parse_ollama_show(payload)


def resolve_ollama_window(
    info: OllamaModelInfo | None, *, num_ctx: int | None = None
) -> ContextWindow | None:
    """Resolve the window an Ollama request will actually get.

    Precedence mirrors the server's: a `num_ctx` on the request, then the
    Modelfile's, then the server default. A value above the model's trained
    maximum is clamped to it, as the server does.

    Args:
        info: What `/api/show` reported, or `None` when it could not be asked.
        num_ctx: The `num_ctx` the request will carry, if any.

    Returns:
        The window, or `None` when nothing is known (an older server with no
        `num_ctx` configured): the caller keeps its previous behaviour.
    """
    max_context = info.max_context if info else None

    def _clamped(tokens: int, source: str) -> ContextWindow:
        if max_context is not None and tokens > max_context:
            return ContextWindow(max_context, "model-max", max_context)
        return ContextWindow(tokens, source, max_context)

    explicit = _positive_int(num_ctx)
    if explicit is not None:
        return _clamped(explicit, "num_ctx")
    if info is None:
        return None
    if info.modelfile_num_ctx is not None:
        return _clamped(info.modelfile_num_ctx, "modelfile")
    if info.serving_context is not None:
        return _clamped(info.serving_context, "server-default")
    return None


@dataclass(frozen=True, slots=True)
class FitPlan:
    """How the harness should shrink for a context window.

    Attributes:
        harness_profile: Profile to build with (`lean` or the requested one).
        memory_token_budget: Cap on injected instruction files in tokens, or
            `None` for no cap beyond the per-file limit.
        tool_result_token_budget: Size in tokens above which a tool result is
            saved to a file and replaced by a preview
            (`FeatureConfig(tool_result_token_limit=...)`), or `None` to keep
            the SDK default.
        notes: Human-readable lines explaining each adjustment, for the log
            and the session banner.
    """

    harness_profile: str | None
    memory_token_budget: int | None = None
    tool_result_token_budget: int | None = None
    notes: tuple[str, ...] = ()

    @property
    def adjusted(self) -> bool:
        """Whether anything differs from an unconstrained build."""
        return bool(self.notes)

    @property
    def memory_char_budget(self) -> int | None:
        """The memory budget in characters (`MemoryMiddleware(max_total_chars=...)`), or `None`."""
        if self.memory_token_budget is None:
            return None
        return self.memory_token_budget * CHARS_PER_TOKEN


def model_window(model: object) -> int | None:
    """Return a chat model's context window from its profile, or `None` when it has none.

    Args:
        model: A chat model instance (anything with a `profile` mapping).

    Returns:
        `profile["max_input_tokens"]` when it is a positive integer.
    """
    profile = getattr(model, "profile", None)
    if not isinstance(profile, dict):
        return None
    value = profile.get("max_input_tokens")
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and value > 0
        else None
    )


def plan_fit(window: int | None, *, requested_profile: str | None = None) -> FitPlan:
    """Decide how to fit the harness into `window` tokens.

    Args:
        window: The effective context window, or `None` when unknown.
        requested_profile: A harness profile the user asked for explicitly
            (for example `lean` from `--mini`); it is never overridden.

    Returns:
        The plan. With an unknown or roomy window it changes nothing.
    """
    if window is None:
        return FitPlan(harness_profile=requested_profile)

    notes: list[str] = []
    tool_budget: int | None = int(window * TOOL_RESULT_WINDOW_SHARE)
    if tool_budget is not None and tool_budget >= DEFAULT_TOOL_RESULT_TOKENS:
        tool_budget = None
    tool_note = (
        f"Tool results over {tool_budget:,} tokens ({TOOL_RESULT_WINDOW_SHARE:.0%} of the window) "
        "are saved to a file and shown as a preview."
        if tool_budget is not None
        else None
    )

    if window > LEAN_WINDOW_MAX:
        return FitPlan(
            harness_profile=requested_profile,
            tool_result_token_budget=tool_budget,
            notes=(tool_note,) if tool_note else (),
        )

    profile = requested_profile
    if requested_profile is None:
        profile = LEAN_PROFILE
        notes.append(
            f"Context window is {window:,} tokens: using the lean harness profile (fewer tools, shorter prompt)."
        )

    budget = int(window * MEMORY_WINDOW_SHARE)
    notes.append(
        f"Project instruction files are capped at {budget:,} tokens ({MEMORY_WINDOW_SHARE:.0%} of the window)."
    )
    if tool_note:
        notes.append(tool_note)

    if window < MIN_USABLE_WINDOW:
        notes.append(
            f"A {window:,}-token window leaves almost no room for the conversation after the harness prompt. "
            f"Raise `num_ctx` to {MIN_USABLE_WINDOW:,} or more for agent work."
        )
    return FitPlan(
        harness_profile=profile,
        memory_token_budget=budget,
        tool_result_token_budget=tool_budget,
        notes=tuple(notes),
    )
