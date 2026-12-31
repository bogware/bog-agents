"""Bounded retry-with-backoff around provider model calls.

Wraps the model call (only — not tool calls, which may have side
effects) and retries on transient errors. Backoff is exponential with
jitter, bounded by ``max_attempts`` and ``max_delay``.

Defaults are deliberately conservative: 3 attempts (1 try + 2 retries),
1s initial delay, 16s max delay, 2x multiplier. The retry policy is
configurable per-instance.

What we retry on:

- ``anthropic.APITimeoutError`` / ``APIConnectionError`` / 5xx
- ``openai.APITimeoutError`` / ``APIConnectionError`` / 5xx
- Generic ``TimeoutError`` / ``ConnectionError``

What we DON'T retry on:

- 4xx errors (auth, rate-limit-overshoot, bad-request — retrying won't help)
- ``KeyboardInterrupt`` / ``SystemExit`` / ``CancelledError``

Retries are emitted as ``provider.retry`` structured-log events when
the CLI's observability module is importable; otherwise they are
silent except for a warning log line.

That default policy suits a local runtime. A hosted API wants a different
one, and both parts are injectable: `retry_on` chooses which failures get
another attempt (`retryable_at_request_start` retries rate limits and server
errors but never a timeout), and `delay_for` supplies the wait the provider
asked for (a `retry-after` header), which replaces the computed backoff and
ends the retries when it is longer than `max_delay_s`.
"""

from __future__ import annotations

import asyncio
import email.utils
import logging
import random
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from langchain.agents.middleware.types import AgentMiddleware

if TYPE_CHECKING:
    from langchain.agents.middleware.types import ModelRequest, ModelResponse

logger = logging.getLogger(__name__)


# Default policy. Mirror constants are in libs/cli/bog_agents_cli/_constants.py;
# the SDK avoids importing CLI-only modules.
_DEFAULT_MAX_ATTEMPTS = 3
_DEFAULT_INITIAL_DELAY_S = 1.0
_DEFAULT_MAX_DELAY_S = 16.0
_DEFAULT_BACKOFF_FACTOR = 2.0


def _is_retryable(exc: BaseException) -> bool:
    """Heuristically classify an exception as retryable.

    Strategy: name-match against known provider error classes (so we
    don't have to import anthropic/openai unconditionally), with a
    fallback for generic networking exceptions.
    """
    name = type(exc).__name__
    # Provider-specific transient errors.
    transient_names = {
        "APITimeoutError",
        "APIConnectionError",
        "APIServiceUnavailableError",
        "InternalServerError",
        "ServiceUnavailableError",
        "OverloadedError",
        "ConnectionError",
        "ConnectError",
        "ConnectTimeout",
        "ReadTimeout",
        "ReadTimeoutError",
        "RemoteProtocolError",
    }
    if name in transient_names:
        return True
    # 5xx HTTP status if the exception carries one.
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and 500 <= status < 600:
        return True
    # Generic stdlib networking exceptions.
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    return False


_CONNECT_ERROR_NAMES = frozenset({"APIConnectionError", "ConnectError", "ConnectTimeout"})
_RATE_LIMIT_STATUS = 429
_SERVER_ERROR_FLOOR = 500
_SERVER_ERROR_CEILING = 600


def retryable_at_request_start(exc: BaseException, *, rate_limits: bool = True) -> bool:
    """Whether `exc` is a hosted-API failure that happened before any output and may pass on its own.

    Retries a refused request (HTTP 429 when `rate_limits`, any 5xx including
    Anthropic's 529 "overloaded") and a connection that could not be opened.
    It does not retry a timeout: a request that hung for its whole deadline
    would make the user wait that long again, in silence. A status error is
    raised when the response opens, so nothing has been streamed yet; an error
    that arrives mid-stream carries the response's 200 and is left alone.

    Args:
        exc: The exception the model call raised.
        rate_limits: Whether HTTP 429 counts. Pass `False` when something else
            (a failover to another model) should handle rate limits.

    Returns:
        `True` when another attempt is worth making.
    """
    name = type(exc).__name__
    if "Timeout" in name or isinstance(exc, TimeoutError):
        return False
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        if status == _RATE_LIMIT_STATUS:
            return rate_limits
        return _SERVER_ERROR_FLOOR <= status < _SERVER_ERROR_CEILING
    return name in _CONNECT_ERROR_NAMES


def retry_after_header(exc: BaseException, *, now: float | None = None) -> float | None:
    """The wait a failed request's `retry-after` header asks for, in seconds.

    Reads only `retry-after-ms` and `retry-after`. The rate-limit *reset*
    headers say when a quota window ends, which is a different question and is
    what `provider_failover.retry_after_seconds` answers.

    Args:
        exc: The exception the model call raised; the header is looked for on
            `exc.response.headers` and then `exc.headers`.
        now: Current epoch seconds, for a header given as an HTTP date.

    Returns:
        Seconds to wait (never negative), or `None` when the header is absent or unreadable.
    """
    raw = getattr(getattr(exc, "response", None), "headers", None) or getattr(exc, "headers", None)
    if raw is None:
        return None
    try:
        headers = {str(k).lower(): str(v).strip() for k, v in dict(raw).items()}
    except Exception:
        return None
    millis = headers.get("retry-after-ms")
    if millis:
        try:
            return max(0.0, float(millis) / 1000.0)
        except ValueError:
            pass
    value = headers.get("retry-after")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value).timestamp()
    except (TypeError, ValueError):
        return None
    return max(0.0, when - (time.time() if now is None else now))


def _compute_delay(
    attempt: int,
    *,
    initial_s: float,
    factor: float,
    max_s: float,
) -> float:
    """Exponential backoff with full jitter, bounded by ``max_s``."""
    raw = initial_s * (factor**attempt)
    capped = min(raw, max_s)
    # Full jitter: pick a uniform value in [0, capped]. This avoids
    # synchronized retry storms across multiple concurrent agents.
    return random.uniform(0, capped)


def _emit_retry(*, attempt: int, delay_s: float, error_type: str, model: str | None) -> None:
    """Best-effort structured log; never raises."""
    try:
        # Lazy CLI import: when running inside the CLI process we get
        # registry-backed metrics for free. SDK-only callers (e.g.
        # someone importing bog-agents from a notebook) get plain logs.
        from bog_agents_cli._observability import EVT_PROVIDER_RETRY, log_event

        log_event(
            EVT_PROVIDER_RETRY,
            label=model or "unknown",
            attempt=attempt,
            delay_ms=int(delay_s * 1000),
            error_type=error_type,
        )
    except Exception:
        logger.warning(
            "provider retry: attempt=%d delay=%.2fs error=%s model=%s",
            attempt,
            delay_s,
            error_type,
            model,
        )


__all__ = [
    "ProviderRetryMiddleware",
    "retry_after_header",
    "retryable_at_request_start",
]


class ProviderRetryMiddleware(AgentMiddleware[Any, Any, Any]):
    """Retry transient provider failures with bounded exponential backoff.

    Use::

        agent = create_agent(
            model="claude-sonnet-4-6",
            middleware=[ProviderRetryMiddleware()],
        )

    Or with a custom policy::

        agent = create_agent(
            middleware=[ProviderRetryMiddleware(max_attempts=5, initial_delay_s=0.5)],
        )

    Tool calls are NOT retried by this middleware — they may have side
    effects, and retrying after a partially-applied effect is a worse
    outcome than reporting the failure to the agent.
    """

    def __init__(
        self,
        *,
        max_attempts: int = _DEFAULT_MAX_ATTEMPTS,
        initial_delay_s: float = _DEFAULT_INITIAL_DELAY_S,
        max_delay_s: float = _DEFAULT_MAX_DELAY_S,
        backoff_factor: float = _DEFAULT_BACKOFF_FACTOR,
        retry_on: Callable[[BaseException], bool] | None = None,
        delay_for: Callable[[BaseException], float | None] | None = None,
    ) -> None:
        """Set the retry policy.

        Args:
            max_attempts: Total attempts, the first one included.
            initial_delay_s: Upper bound of the first backoff.
            max_delay_s: Upper bound of any wait.
            backoff_factor: Growth of the backoff bound per attempt.
            retry_on: Which failures get another attempt. Defaults to the
                transient-error heuristic described in the module docstring.
            delay_for: The wait the provider asked for, in seconds, or `None`
                when it did not say. A wait longer than `max_delay_s` ends the
                retries and the failure is raised.
        """
        super().__init__()
        if max_attempts < 1:
            msg = f"max_attempts must be >= 1, got {max_attempts}"
            raise ValueError(msg)
        self._max_attempts = max_attempts
        self._initial_delay_s = max(0.0, initial_delay_s)
        self._max_delay_s = max(self._initial_delay_s, max_delay_s)
        self._backoff_factor = max(1.0, backoff_factor)
        self._retry_on = retry_on or _is_retryable
        self._delay_for = delay_for

    def _next_delay(self, exc: BaseException, attempt: int) -> float | None:
        """Seconds to wait before the next attempt, or `None` to give up now.

        Args:
            exc: The failure being retried.
            attempt: How many attempts have failed so far.

        Returns:
            The wait, or `None` when the provider asked for longer than `max_delay_s`.
        """
        asked: float | None = None
        if self._delay_for is not None:
            try:
                asked = self._delay_for(exc)
            except Exception:
                logger.debug("provider retry: delay_for raised; using backoff", exc_info=True)
        if asked is not None:
            return None if asked > self._max_delay_s else max(0.0, asked)
        return _compute_delay(
            attempt - 1,
            initial_s=self._initial_delay_s,
            factor=self._backoff_factor,
            max_s=self._max_delay_s,
        )

    async def awrap_model_call(  # type: ignore[override]
        self,
        request: ModelRequest,
        call_next: Any,
    ) -> ModelResponse:
        return await self._call_with_retries(request, call_next)

    def wrap_model_call(  # type: ignore[override]
        self,
        request: ModelRequest,
        call_next: Any,
    ) -> ModelResponse:
        # Sync path: retry without backoff (we'd need an event loop to
        # await asyncio.sleep). Use ``time.sleep`` instead.
        attempt = 0
        last_exc: BaseException | None = None
        model_name = self._extract_model_name(request)
        while attempt < self._max_attempts:
            try:
                return call_next(request)
            except (KeyboardInterrupt, SystemExit):
                raise
            except BaseException as exc:
                if not self._retry_on(exc):
                    raise
                last_exc = exc
                attempt += 1
                if attempt >= self._max_attempts:
                    break
                delay = self._next_delay(exc, attempt)
                if delay is None:
                    break
                _emit_retry(
                    attempt=attempt,
                    delay_s=delay,
                    error_type=type(exc).__name__,
                    model=model_name,
                )
                time.sleep(delay)
        # Exhausted retries — re-raise the last exception.
        assert last_exc is not None
        raise last_exc

    async def _call_with_retries(
        self,
        request: ModelRequest,
        call_next: Any,
    ) -> ModelResponse:
        attempt = 0
        last_exc: BaseException | None = None
        model_name = self._extract_model_name(request)
        while attempt < self._max_attempts:
            try:
                return await call_next(request)
            except (KeyboardInterrupt, SystemExit, asyncio.CancelledError):
                raise
            except BaseException as exc:
                if not self._retry_on(exc):
                    raise
                last_exc = exc
                attempt += 1
                if attempt >= self._max_attempts:
                    break
                delay = self._next_delay(exc, attempt)
                if delay is None:
                    break
                _emit_retry(
                    attempt=attempt,
                    delay_s=delay,
                    error_type=type(exc).__name__,
                    model=model_name,
                )
                await asyncio.sleep(delay)
        assert last_exc is not None
        raise last_exc

    @staticmethod
    def _extract_model_name(request: Any) -> str | None:
        """Best-effort extract a model name from the request for logging."""
        for attr in ("model", "model_name"):
            value = getattr(request, attr, None)
            if isinstance(value, str):
                return value
            inner = getattr(value, "model", None)
            if isinstance(inner, str):
                return inner
        return None
