"""A turn's spend is the sum of its requests as the provider bills them."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from langchain_core.messages import AIMessage
from rich.console import Console

from bog_agents_cli import cost_controller as cc, usage_controller as uc
from bog_agents_cli.session_stats import ModelStats, SessionStats, cache_counts

M = 1_000_000
SONNET = "anthropic:claude-sonnet-5-6"
HAIKU = "anthropic:claude-haiku-5-5"


class TestRecordRequest:
    def test_cache_tokens_are_kept_and_priced_at_their_own_rates(self) -> None:
        stats = SessionStats()
        stats.record_request(SONNET, 20_000, 500, cache_read=18_000, cache_write=1_000)

        entry = stats.per_model[SONNET]
        assert (
            entry.input_tokens,
            entry.cache_read_tokens,
            entry.cache_write_tokens,
        ) == (20_000, 18_000, 1_000)
        assert cc.turn_cost_usd(stats) == pytest.approx(
            (1_000 * 2.0 + 18_000 * 0.10 + 1_000 * 2.50 + 500 * 10.0) / M
        )

    def test_without_cache_counts_every_input_token_pays_the_input_rate(self) -> None:
        stats = SessionStats()
        stats.record_request(SONNET, M, 0)

        assert cc.turn_cost_usd(stats) == pytest.approx(2.0)

    def test_each_request_is_priced_on_its_own(self) -> None:
        """Two 60K Haiku prompts stay under the 100K long-prompt threshold; their sum does not decide the rate."""
        two_short = SessionStats()
        two_short.record_request(HAIKU, 60_000, 0)
        two_short.record_request(HAIKU, 60_000, 0)
        one_long = SessionStats()
        one_long.record_request(HAIKU, 120_000, 0)

        assert cc.turn_cost_usd(two_short) == pytest.approx(0.012)
        assert cc.turn_cost_usd(one_long) == pytest.approx(0.060)

    def test_a_local_model_costs_nothing(self) -> None:
        stats = SessionStats()
        stats.record_request("ollama:qwen3-coder:30b", 50_000, 2_000)

        assert cc.turn_cost_usd(stats) == 0.0

    def test_merging_turns_adds_their_dollars_and_cache_counts(self) -> None:
        session = SessionStats()
        for _ in range(2):
            turn = SessionStats()
            turn.record_request(
                SONNET, 20_000, 500, cache_read=18_000, cache_write=1_000
            )
            session.merge(turn)

        entry = session.per_model[SONNET]
        assert (entry.cache_read_tokens, entry.cache_write_tokens) == (36_000, 2_000)
        assert cc.turn_cost_usd(session) == pytest.approx(2 * 0.0113)

    def test_counts_built_by_hand_are_priced_from_their_totals(self) -> None:
        stats = SessionStats()
        stats.per_model[SONNET] = ModelStats(
            request_count=1,
            input_tokens=20_000,
            output_tokens=500,
            cache_read_tokens=18_000,
        )

        assert cc.turn_cost_usd(stats) == pytest.approx(
            (2_000 * 2.0 + 18_000 * 0.10 + 500 * 10.0) / M
        )


class TestCacheCounts:
    def test_langchain_usage_metadata(self) -> None:
        usage = {
            "input_tokens": 9,
            "input_token_details": {"cache_read": 5, "cache_creation": 3},
        }

        assert cache_counts(usage) == (5, 3)

    def test_no_details(self) -> None:
        assert cache_counts({"input_tokens": 9}) == (0, 0)
        assert cache_counts({"input_tokens": 9, "input_token_details": None}) == (0, 0)


class TestResponseStrip:
    def test_the_cache_read_rate_is_the_models_own(self) -> None:
        """Sonnet 5 and Sonnet 5.6 share an input price; their cache reads cost 10% and 5% of it."""
        older = uc.price_usd(
            "claude-sonnet-5", input_tokens=0, output_tokens=0, cache_read=M
        )
        newer = uc.price_usd(
            "claude-sonnet-5-6", input_tokens=0, output_tokens=0, cache_read=M
        )

        assert (older, newer) == (pytest.approx(0.20), pytest.approx(0.10))

    def test_the_strip_and_the_ledger_agree(self) -> None:
        usage = {
            "input_tokens": 20_000,
            "output_tokens": 500,
            "input_token_details": {"cache_read": 18_000, "cache_creation": 1_000},
        }
        stats = SessionStats()
        stats.record_request(SONNET, 20_000, 500, cache_read=18_000, cache_write=1_000)

        assert uc.usage_from_metadata(usage, model=SONNET).usd == pytest.approx(
            cc.turn_cost_usd(stats)
        )


class TestHeadlessRun:
    def test_a_streamed_reply_records_its_cache_split(self) -> None:
        from bog_agents_cli.non_interactive import StreamState, _process_ai_message

        message = AIMessage(
            content="done",
            usage_metadata={
                "input_tokens": 20_000,
                "output_tokens": 500,
                "total_tokens": 20_500,
                "input_token_details": {"cache_read": 18_000, "cache_creation": 1_000},
            },
        )
        state = StreamState(quiet=True, stream=False)
        with patch("bog_agents_cli.non_interactive.settings") as settings:
            settings.model_name = SONNET
            _process_ai_message(message, state, Console(quiet=True))

        assert state.stats.per_model[SONNET].cache_read_tokens == 18_000
        assert cc.turn_cost_usd(state.stats) == pytest.approx(0.0113)

    def test_the_final_stats_report_cache_tokens_and_cost(self) -> None:
        from bog_agents_cli.non_interactive import _stats_payload

        stats = SessionStats()
        stats.record_request(SONNET, 20_000, 500, cache_read=18_000, cache_write=1_000)
        stats.record_request(SONNET, 21_000, 100, cache_read=20_000)

        payload = _stats_payload(stats, 1.23456)

        assert payload["input_tokens"] == 41_000
        assert (payload["cache_read_tokens"], payload["cache_write_tokens"]) == (
            38_000,
            1_000,
        )
        assert payload["cost_usd"] == pytest.approx(
            0.0113 + (1_000 * 2.0 + 20_000 * 0.10 + 100 * 10.0) / M
        )
        assert payload["wall_time_seconds"] == 1.235

    def test_a_local_run_reports_zero_cost(self) -> None:
        from bog_agents_cli.non_interactive import _stats_payload

        stats = SessionStats()
        stats.record_request("ollama:gpt-oss:20b", 6_000, 34)

        assert _stats_payload(stats, 8.4)["cost_usd"] == 0.0
