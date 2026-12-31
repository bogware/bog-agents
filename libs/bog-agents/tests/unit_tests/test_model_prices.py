"""Requests are priced as the provider bills them: per model, cache reads and writes at their own rates, long prompts at theirs."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage

from bog_agents.middleware.cost_tracker import (
    CostTracker,
    CostTrackerMiddleware,
    model_price,
    price_for_model,
    request_cost_usd,
    split_usage,
    usage_cost_usd,
)

M = 1_000_000


class TestListPrices:
    """The rows read from the providers' price pages on `PRICES_AS_OF`."""

    @pytest.mark.parametrize(
        ("model", "expected"),
        [
            ("claude-haiku-4-5", (1.0, 5.0)),
            ("claude-haiku-5-5", (0.10, 0.50)),
            ("claude-sonnet-4-6", (3.0, 15.0)),
            ("claude-sonnet-5", (2.0, 10.0)),
            ("claude-sonnet-5-5", (2.0, 10.0)),
            ("claude-sonnet-5-6", (2.0, 10.0)),
            ("claude-opus-4-1", (15.0, 75.0)),
            ("claude-opus-4-5", (5.0, 25.0)),
            ("claude-opus-4-8", (5.0, 25.0)),
            ("claude-opus-5", (5.0, 25.0)),
            ("claude-opus-5-5", (4.0, 20.0)),
            ("claude-opus-5-6", (4.0, 20.0)),
            ("claude-fable-5-1", (10.0, 50.0)),
            ("claude-fable-5-2", (8.0, 40.0)),
            ("gpt-5.4-mini", (0.75, 4.50)),
            ("gpt-5.4", (2.50, 15.0)),
            ("gpt-5.5", (5.0, 30.0)),
            ("gpt-6.2-sol", (2.0, 10.0)),
            ("gpt-4o-mini", (0.15, 0.60)),
            ("gemini-3.1-pro-preview", (2.0, 12.0)),
        ],
    )
    def test_base_rates(self, model: str, expected: tuple[float, float]) -> None:
        assert price_for_model(model) == expected

    @pytest.mark.parametrize(
        ("spec", "same_as"),
        [
            ("anthropic:claude-sonnet-5-6", "claude-sonnet-5-6"),
            ("us.anthropic.claude-haiku-4-5-20251001-v1:0", "claude-haiku-4-5"),
            ("claude-opus-4-5-20251101", "claude-opus-4-5"),
            ("claude-opus-4-20250514", "claude-opus-4"),
            ("openai:gpt-5.4-mini-2026-03-17", "gpt-5.4-mini"),
            ("openrouter/anthropic/claude-opus-5-5", "claude-opus-5-5"),
        ],
    )
    def test_the_shapes_a_model_id_arrives_in(self, spec: str, same_as: str) -> None:
        assert model_price(spec) is model_price(same_as)

    @pytest.mark.parametrize(
        ("unknown", "family_newest"),
        [
            ("claude-sonnet-5-7", "claude-sonnet-5-6"),
            ("claude-sonnet-6", "claude-sonnet-5-6"),
            ("claude-opus-4-9", "claude-opus-5-6"),
            ("claude-haiku-6", "claude-haiku-5-5"),
        ],
    )
    def test_a_model_newer_than_the_table_is_priced_like_the_newest_of_its_family(self, unknown: str, family_newest: str) -> None:
        assert model_price(unknown) is model_price(family_newest)

    def test_a_minor_openai_version_falls_back_to_its_major(self) -> None:
        assert model_price("gpt-5.9") is model_price("gpt-5")

    def test_a_local_model_has_no_price(self) -> None:
        assert model_price("ollama:qwen3-coder:30b") is None
        assert request_cost_usd("ollama:gpt-oss:20b", input_tokens=10_000, output_tokens=500) is None


class TestOneRequest:
    def test_cache_reads_and_writes_have_their_own_rates(self) -> None:
        cost = request_cost_usd("claude-sonnet-5-6", input_tokens=1_000, output_tokens=500, cache_read=18_000, cache_write=1_000)

        assert cost == pytest.approx((1_000 * 2.0 + 18_000 * 0.10 + 1_000 * 2.50 + 500 * 10.0) / M)

    def test_the_cache_read_rate_is_per_model_not_a_fixed_share_of_input(self) -> None:
        """Sonnet 5 and Sonnet 5.6 share an input price and differ on cache reads."""
        older = request_cost_usd("claude-sonnet-5", input_tokens=0, output_tokens=0, cache_read=M)
        newer = request_cost_usd("claude-sonnet-5-6", input_tokens=0, output_tokens=0, cache_read=M)

        assert (older, newer) == (pytest.approx(0.20), pytest.approx(0.10))

    def test_openai_cached_input_is_discounted_and_a_write_costs_the_input_rate(self) -> None:
        cost = request_cost_usd("gpt-5.4-mini", input_tokens=1_000, output_tokens=0, cache_read=9_000, cache_write=1_000)

        assert cost == pytest.approx((2_000 * 0.75 + 9_000 * 0.075) / M)

    def test_haiku_under_the_long_prompt_threshold(self) -> None:
        cost = request_cost_usd("claude-haiku-5-5", input_tokens=10_000, output_tokens=1_000, cache_read=90_000)

        assert cost == pytest.approx((10_000 * 0.10 + 90_000 * 0.01 + 1_000 * 0.50) / M)

    def test_haiku_over_the_threshold_pays_the_higher_rates_on_the_whole_request(self) -> None:
        """Cached tokens count toward the prompt length, and are billed at the higher cache rate too."""
        cost = request_cost_usd("claude-haiku-5-5", input_tokens=10_000, output_tokens=1_000, cache_read=90_001)

        assert cost == pytest.approx((10_000 * 0.50 + 90_001 * 0.05 + 1_000 * 2.50) / M)

    def test_openai_long_context_rates(self) -> None:
        short = request_cost_usd("gpt-5.4", input_tokens=272_000, output_tokens=1_000)
        long = request_cost_usd("gpt-5.4", input_tokens=272_001, output_tokens=1_000)

        assert short == pytest.approx((272_000 * 2.50 + 1_000 * 15.0) / M)
        assert long == pytest.approx((272_001 * 5.0 + 1_000 * 22.50) / M)

    def test_a_model_without_long_rates_has_one_price(self) -> None:
        assert request_cost_usd("claude-sonnet-5-6", input_tokens=900_000, output_tokens=0) == pytest.approx(1.80)


class TestUsageMetadata:
    def test_cached_tokens_are_taken_out_of_the_input_count(self) -> None:
        usage = {"input_tokens": 20_000, "output_tokens": 500, "input_token_details": {"cache_read": 18_000, "cache_creation": 1_000}}

        assert split_usage(usage) == (1_000, 500, 18_000, 1_000)
        assert usage_cost_usd("anthropic:claude-sonnet-5-6", usage) == pytest.approx(0.0113)

    def test_a_provider_that_reports_cached_tokens_separately_is_left_alone(self) -> None:
        usage = {"input_tokens": 500, "output_tokens": 10, "input_token_details": {"cache_read": 4_000}}

        assert split_usage(usage) == (500, 10, 4_000, 0)

    def test_only_a_total(self) -> None:
        assert split_usage({"total_tokens": 1_234}) == (1_234, 0, 0, 0)

    def test_no_details(self) -> None:
        assert split_usage({"input_tokens": 100, "output_tokens": 7}) == (100, 7, 0, 0)


class TestCostTracker:
    def test_a_cached_session_costs_what_the_provider_charges(self) -> None:
        tracker = CostTracker(model_name="anthropic:claude-sonnet-5-6")
        tracker.record_usage(input_tokens=20_000, output_tokens=500, cache_write=19_000)
        tracker.record_usage(input_tokens=21_000, output_tokens=500, cache_read=19_000, cache_write=1_000)

        expected = (1_000 * 2.0 + 19_000 * 2.50 + 500 * 10.0) + (1_000 * 2.0 + 19_000 * 0.10 + 1_000 * 2.50 + 500 * 10.0)
        assert tracker.estimated_cost_usd == pytest.approx(expected / M)
        assert tracker.input_tokens == 41_000  # the displayed total still counts every prompt token

    def test_long_prompts_are_billed_per_request(self) -> None:
        """Two 60K Haiku requests stay at the base rate; one 120K request does not."""
        two_short = CostTracker(model_name="claude-haiku-5-5")
        two_short.record_usage(input_tokens=60_000)
        two_short.record_usage(input_tokens=60_000)
        one_long = CostTracker(model_name="claude-haiku-5-5")
        one_long.record_usage(input_tokens=120_000)

        assert two_short.estimated_cost_usd == pytest.approx(0.012)
        assert one_long.estimated_cost_usd == pytest.approx(0.060)

    def test_totals_set_directly_are_priced_at_the_base_rates(self) -> None:
        tracker = CostTracker(model_name="claude-opus-5-6", input_tokens=M, output_tokens=M, cache_read_tokens=500_000)

        assert tracker.estimated_cost_usd == pytest.approx(0.5 * 4.0 + 0.5 * 0.20 + 20.0)

    def test_an_unpriced_model_keeps_the_documented_default(self) -> None:
        tracker = CostTracker(model_name="unpriced-xyz")
        tracker.record_usage(input_tokens=M, output_tokens=M, cache_read=900_000)

        assert tracker.estimated_cost_usd == 20.0

    def test_the_budget_is_measured_in_real_dollars(self) -> None:
        """A long cached Haiku session used to hit a $1 cap after about 1.2M prompt tokens; it costs 2 cents."""
        tracker = CostTracker(model_name="claude-haiku-5-5", budget_usd=1.0)
        for _ in range(40):
            tracker.record_usage(input_tokens=50_000, output_tokens=300, cache_read=49_000)

        assert tracker.estimated_cost_usd == pytest.approx(40 * (1_000 * 0.10 + 49_000 * 0.01 + 300 * 0.50) / M)
        assert not tracker.budget_exceeded


class TestMiddlewareRecording:
    def _response(self, message: AIMessage) -> object:
        return SimpleNamespace(result=[message])

    def test_usage_metadata_carries_the_cache_split(self) -> None:
        mw = CostTrackerMiddleware(model_name="claude-sonnet-5-6")
        message = AIMessage(
            content="ok",
            usage_metadata={
                "input_tokens": 20_000,
                "output_tokens": 500,
                "total_tokens": 20_500,
                "input_token_details": {"cache_read": 18_000, "cache_creation": 1_000},
            },
        )

        mw._record_usage_from_response(self._response(message))

        assert (mw.tracker.input_tokens, mw.tracker.cache_read_tokens, mw.tracker.cache_write_tokens) == (20_000, 18_000, 1_000)
        assert mw.tracker.estimated_cost_usd == pytest.approx(0.0113)

    def test_raw_anthropic_usage_leaves_cached_tokens_out_of_input(self) -> None:
        mw = CostTrackerMiddleware(model_name="claude-sonnet-5-6")
        message = AIMessage(
            content="ok",
            response_metadata={
                "usage": {"input_tokens": 1_000, "output_tokens": 500, "cache_read_input_tokens": 18_000, "cache_creation_input_tokens": 1_000}
            },
        )

        mw._record_usage_from_response(self._response(message))

        assert mw.tracker.input_tokens == 20_000
        assert mw.tracker.estimated_cost_usd == pytest.approx(0.0113)
