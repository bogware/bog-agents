"""Unit tests for ProviderRetryMiddleware."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from bog_agents.middleware.provider_retry import (
    ProviderRetryMiddleware,
    _compute_delay,
    _is_retryable,
)


class _FakeAPITimeout(Exception):
    """Mimics anthropic.APITimeoutError by class name."""


_FakeAPITimeout.__name__ = "APITimeoutError"


class _FakeOverloaded(Exception):
    pass


_FakeOverloaded.__name__ = "OverloadedError"


class _FakeAuthError(Exception):
    """4xx — not retryable."""


_FakeAuthError.__name__ = "AuthenticationError"


class _FakeWith5xx(Exception):
    def __init__(self) -> None:
        super().__init__("server error")
        self.status_code = 503


class TestIsRetryable:
    def test_anthropic_timeout_class_name_is_retryable(self):
        assert _is_retryable(_FakeAPITimeout())

    def test_overloaded_is_retryable(self):
        assert _is_retryable(_FakeOverloaded())

    def test_4xx_auth_not_retryable(self):
        assert not _is_retryable(_FakeAuthError())

    def test_5xx_status_code_retryable(self):
        assert _is_retryable(_FakeWith5xx())

    def test_stdlib_timeout_retryable(self):
        assert _is_retryable(TimeoutError())

    def test_connection_error_retryable(self):
        assert _is_retryable(ConnectionError())

    def test_value_error_not_retryable(self):
        assert not _is_retryable(ValueError("bad input"))


class TestBackoff:
    def test_jitter_is_within_bounds(self):
        for _ in range(50):
            delay = _compute_delay(0, initial_s=1.0, factor=2.0, max_s=16.0)
            assert 0 <= delay <= 1.0

    def test_capped_at_max(self):
        # attempt=10 with factor=2 → raw delay would be 1024s; cap is 16.
        for _ in range(20):
            delay = _compute_delay(10, initial_s=1.0, factor=2.0, max_s=16.0)
            assert 0 <= delay <= 16.0


class TestRetryMiddleware:
    def test_init_validates_max_attempts(self):
        with pytest.raises(ValueError, match="max_attempts"):
            ProviderRetryMiddleware(max_attempts=0)

    def test_clamps_initial_delay_negative_to_zero(self):
        m = ProviderRetryMiddleware(initial_delay_s=-5.0)
        assert m._initial_delay_s == 0.0

    async def test_retries_on_retryable_error_then_succeeds(self):
        mw = ProviderRetryMiddleware(max_attempts=3, initial_delay_s=0.001, max_delay_s=0.01)
        attempts = {"count": 0}

        async def call_next(_request: Any) -> str:
            attempts["count"] += 1
            if attempts["count"] < 2:
                raise _FakeAPITimeout
            return "ok"

        result = await mw.awrap_model_call(object(), call_next)
        assert result == "ok"
        assert attempts["count"] == 2

    async def test_does_not_retry_non_retryable(self):
        mw = ProviderRetryMiddleware(max_attempts=5, initial_delay_s=0.001)
        attempts = {"count": 0}

        async def call_next(_request: Any) -> str:
            attempts["count"] += 1
            msg = "bad key"
            raise _FakeAuthError(msg)

        with pytest.raises(_FakeAuthError):
            await mw.awrap_model_call(object(), call_next)
        assert attempts["count"] == 1

    async def test_exhausts_attempts_then_raises(self):
        mw = ProviderRetryMiddleware(max_attempts=3, initial_delay_s=0.001, max_delay_s=0.01)
        attempts = {"count": 0}

        async def call_next(_request: Any) -> str:
            attempts["count"] += 1
            raise _FakeAPITimeout

        with pytest.raises(_FakeAPITimeout):
            await mw.awrap_model_call(object(), call_next)
        assert attempts["count"] == 3

    async def test_keyboard_interrupt_passes_through(self):
        mw = ProviderRetryMiddleware(max_attempts=5, initial_delay_s=0.001)

        async def call_next(_request: Any) -> str:
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            await mw.awrap_model_call(object(), call_next)

    async def test_cancelled_error_passes_through(self):
        mw = ProviderRetryMiddleware(max_attempts=5, initial_delay_s=0.001)

        async def call_next(_request: Any) -> str:
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await mw.awrap_model_call(object(), call_next)

    def test_sync_path_retries(self):
        mw = ProviderRetryMiddleware(max_attempts=3, initial_delay_s=0.001, max_delay_s=0.01)
        attempts = {"count": 0}

        def call_next(_request: Any) -> str:
            attempts["count"] += 1
            if attempts["count"] < 2:
                raise _FakeAPITimeout
            return "ok"

        result = mw.wrap_model_call(object(), call_next)
        assert result == "ok"
        assert attempts["count"] == 2

    def test_extract_model_name_from_request_attr(self):
        class Req:
            model = "claude-sonnet-4-6"

        assert ProviderRetryMiddleware._extract_model_name(Req()) == "claude-sonnet-4-6"

    def test_extract_model_name_returns_none_when_absent(self):
        assert ProviderRetryMiddleware._extract_model_name(object()) is None


# ---------------------------------------------------------------------------
# Hosted-API policy: `retryable_at_request_start` + `retry_after_header`.
# ---------------------------------------------------------------------------


class _StatusError(Exception):
    """A provider status error: `status_code` plus the response headers."""

    def __init__(self, status: int, headers: dict[str, str] | None = None) -> None:
        super().__init__(f"HTTP {status}")
        self.status_code = status
        self.response = type("Response", (), {"headers": headers or {}})()


class _FakeAPIConnection(Exception):
    pass


_FakeAPIConnection.__name__ = "APIConnectionError"


class TestRetryableAtRequestStart:
    @pytest.mark.parametrize("status", [429, 500, 502, 503, 504, 529])
    def test_a_refused_request_is_retried(self, status: int) -> None:
        from bog_agents.middleware.provider_retry import retryable_at_request_start

        assert retryable_at_request_start(_StatusError(status)) is True

    @pytest.mark.parametrize("status", [200, 400, 401, 403, 404, 413, 422])
    def test_a_request_the_provider_rejected_or_answered_is_not(self, status: int) -> None:
        """200 is what a mid-stream error carries: output may already be on screen."""
        from bog_agents.middleware.provider_retry import retryable_at_request_start

        assert retryable_at_request_start(_StatusError(status)) is False

    def test_a_rate_limit_can_be_left_to_something_else(self) -> None:
        from bog_agents.middleware.provider_retry import retryable_at_request_start

        assert retryable_at_request_start(_StatusError(429), rate_limits=False) is False
        assert retryable_at_request_start(_StatusError(529), rate_limits=False) is True

    def test_a_timeout_is_never_retried(self) -> None:
        from bog_agents.middleware.provider_retry import retryable_at_request_start

        assert retryable_at_request_start(_FakeAPITimeout()) is False
        assert retryable_at_request_start(TimeoutError()) is False

    def test_a_connection_that_could_not_be_opened_is_retried(self) -> None:
        from bog_agents.middleware.provider_retry import retryable_at_request_start

        assert retryable_at_request_start(_FakeAPIConnection()) is True
        assert retryable_at_request_start(ValueError("bad input")) is False

    def test_the_real_anthropic_errors_are_classified_the_same_way(self) -> None:
        anthropic = pytest.importorskip("anthropic")
        import httpx

        from bog_agents.middleware.provider_retry import retry_after_header, retryable_at_request_start

        request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")

        def status_error(cls: type, status: int, headers: dict[str, str] | None = None) -> Exception:
            return cls("refused", response=httpx.Response(status, request=request, headers=headers), body=None)

        overloaded = status_error(anthropic.InternalServerError, 529)
        limited = status_error(anthropic.RateLimitError, 429, {"retry-after": "7"})
        bad_key = status_error(anthropic.AuthenticationError, 401)
        mid_stream = status_error(anthropic.APIStatusError, 200)

        assert retryable_at_request_start(overloaded) is True
        assert retryable_at_request_start(limited) is True
        assert retry_after_header(limited) == 7.0
        assert retryable_at_request_start(bad_key) is False
        assert retryable_at_request_start(mid_stream) is False
        assert retryable_at_request_start(anthropic.APITimeoutError(request=request)) is False
        assert retryable_at_request_start(anthropic.APIConnectionError(request=request)) is True


class TestRetryAfterHeader:
    def test_seconds(self) -> None:
        from bog_agents.middleware.provider_retry import retry_after_header

        assert retry_after_header(_StatusError(429, {"Retry-After": "12"})) == 12.0

    def test_milliseconds_win(self) -> None:
        from bog_agents.middleware.provider_retry import retry_after_header

        assert retry_after_header(_StatusError(429, {"retry-after-ms": "1500", "retry-after": "9"})) == 1.5

    def test_an_http_date(self) -> None:
        from bog_agents.middleware.provider_retry import retry_after_header

        header = {"retry-after": "Wed, 21 Oct 2026 07:28:10 GMT"}
        now = 1792567680.0  # ten seconds earlier

        assert retry_after_header(_StatusError(503, header), now=now) == pytest.approx(10.0)

    def test_a_quota_reset_header_is_not_a_retry_after(self) -> None:
        from bog_agents.middleware.provider_retry import retry_after_header

        assert retry_after_header(_StatusError(529, {"anthropic-ratelimit-tokens-reset": "2026-10-21T07:29:00Z"})) is None

    @pytest.mark.parametrize("headers", [{}, {"retry-after": "soon"}, {"retry-after": ""}])
    def test_absent_or_unreadable(self, headers: dict[str, str]) -> None:
        from bog_agents.middleware.provider_retry import retry_after_header

        assert retry_after_header(_StatusError(429, headers)) is None
        assert retry_after_header(ValueError("no response at all")) is None


class TestInjectedPolicy:
    async def test_the_provider_wait_replaces_the_backoff(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from bog_agents.middleware.provider_retry import retry_after_header, retryable_at_request_start

        waits: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            waits.append(seconds)

        monkeypatch.setattr(asyncio, "sleep", fake_sleep)
        mw = ProviderRetryMiddleware(max_attempts=3, max_delay_s=20.0, retry_on=retryable_at_request_start, delay_for=retry_after_header)
        attempts = {"count": 0}

        async def call_next(_request: Any) -> str:
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise _StatusError(429, {"retry-after": "4"})
            return "ok"

        assert await mw.awrap_model_call(object(), call_next) == "ok"
        assert waits == [4.0]

    async def test_a_wait_longer_than_the_cap_surfaces_the_error_at_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from bog_agents.middleware.provider_retry import retry_after_header, retryable_at_request_start

        waits: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            waits.append(seconds)

        monkeypatch.setattr(asyncio, "sleep", fake_sleep)
        mw = ProviderRetryMiddleware(max_attempts=3, max_delay_s=20.0, retry_on=retryable_at_request_start, delay_for=retry_after_header)
        attempts = {"count": 0}

        async def call_next(_request: Any) -> str:
            attempts["count"] += 1
            raise _StatusError(429, {"retry-after": "120"})

        with pytest.raises(_StatusError):
            await mw.awrap_model_call(object(), call_next)
        assert attempts["count"] == 1
        assert waits == []

    async def test_a_timeout_ends_the_turn_under_the_hosted_policy(self) -> None:
        from bog_agents.middleware.provider_retry import retryable_at_request_start

        mw = ProviderRetryMiddleware(max_attempts=3, initial_delay_s=0.001, retry_on=retryable_at_request_start)
        attempts = {"count": 0}

        async def call_next(_request: Any) -> str:
            attempts["count"] += 1
            raise _FakeAPITimeout

        with pytest.raises(_FakeAPITimeout):
            await mw.awrap_model_call(object(), call_next)
        assert attempts["count"] == 1

    async def test_an_overload_without_a_header_backs_off_and_recovers(self) -> None:
        from bog_agents.middleware.provider_retry import retry_after_header, retryable_at_request_start

        mw = ProviderRetryMiddleware(
            max_attempts=3, initial_delay_s=0.001, max_delay_s=0.01, retry_on=retryable_at_request_start, delay_for=retry_after_header
        )
        attempts = {"count": 0}

        async def call_next(_request: Any) -> str:
            attempts["count"] += 1
            if attempts["count"] < 3:
                raise _StatusError(529)
            return "ok"

        assert await mw.awrap_model_call(object(), call_next) == "ok"
        assert attempts["count"] == 3

    def test_the_sync_path_follows_the_same_policy(self) -> None:
        from bog_agents.middleware.provider_retry import retryable_at_request_start

        mw = ProviderRetryMiddleware(max_attempts=3, initial_delay_s=0.001, max_delay_s=0.01, retry_on=retryable_at_request_start)
        attempts = {"count": 0}

        def call_next(_request: Any) -> str:
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise _StatusError(503)
            return "ok"

        assert mw.wrap_model_call(object(), call_next) == "ok"
        assert attempts["count"] == 2

    async def test_a_raising_delay_reader_falls_back_to_backoff(self) -> None:
        def broken(_exc: BaseException) -> float | None:
            msg = "header parser bug"
            raise RuntimeError(msg)

        mw = ProviderRetryMiddleware(max_attempts=2, initial_delay_s=0.001, max_delay_s=0.01, delay_for=broken)
        attempts = {"count": 0}

        async def call_next(_request: Any) -> str:
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise _FakeWith5xx
            return "ok"

        assert await mw.awrap_model_call(object(), call_next) == "ok"
