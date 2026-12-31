"""A headless run counts against the daily ceiling and is recorded in the spend ledger."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bog_agents.spend_ledger import SCOPE_USER
from rich.console import Console

from bog_agents_cli import _env_vars, cost_controller as cc, non_interactive as ni
from bog_agents_cli.session_stats import SessionStats


@pytest.fixture(autouse=True)
def _fresh_ledger(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv(_env_vars.DAILY_CEILING_USD, raising=False)
    cc.reset_spend_ledger()
    yield
    cc.reset_spend_ledger()


def _spent(input_tokens: int = 1_000_000) -> SessionStats:
    """Stats for one request on a priced model ($2 per million input tokens)."""
    stats = SessionStats()
    stats.record_request("claude-sonnet-5-6", input_tokens, 0)
    return stats


async def _run_loop(stream_agent: object) -> None:
    with (
        patch("bog_agents_cli.non_interactive.dispatch_hook", new_callable=AsyncMock),
        patch("bog_agents_cli.non_interactive.dispatch_hook_fire_and_forget"),
        patch("bog_agents_cli.non_interactive._stream_agent", new=stream_agent),
    ):
        await ni._run_agent_loop(
            MagicMock(),
            "task",
            {"configurable": {"thread_id": "t1"}},  # type: ignore[arg-type]
            Console(quiet=True),
            MagicMock(),
            quiet=True,
        )


class TestRunIsRecorded:
    async def test_a_finished_run_adds_its_spend_to_todays_total(self) -> None:
        async def stream(_agent, _input, _config, state, *_rest) -> None:
            state.stats.record_request("claude-sonnet-5-6", 1_000_000, 0)

        await _run_loop(stream)

        assert cc.get_spend_ledger().total_usd(SCOPE_USER) == pytest.approx(2.0)

    async def test_the_project_scope_is_recorded_too(self) -> None:
        async def stream(_agent, _input, _config, state, *_rest) -> None:
            state.stats.record_request("claude-sonnet-5-6", 500_000, 0)

        await _run_loop(stream)

        scope = cc.project_scope(cc.project_key(Path.cwd()))
        assert cc.get_spend_ledger().total_usd(scope) == pytest.approx(1.0)

    async def test_a_run_that_fails_midway_still_records_what_it_spent(self) -> None:
        async def stream(_agent, _input, _config, state, *_rest) -> None:
            state.stats.record_request("claude-sonnet-5-6", 1_000_000, 0)
            msg = "provider went away"
            raise OSError(msg)

        with pytest.raises(OSError, match="provider went away"):
            await _run_loop(stream)

        assert cc.get_spend_ledger().total_usd(SCOPE_USER) == pytest.approx(2.0)

    async def test_a_run_on_an_unpriced_model_writes_nothing(self) -> None:
        async def stream(_agent, _input, _config, state, *_rest) -> None:
            state.stats.record_request("qwen3-coder:30b", 1_000_000, 0)

        await _run_loop(stream)

        assert not cc.spend_db_path().exists()

    def test_a_ledger_that_cannot_be_written_does_not_fail_the_run(self) -> None:
        with patch.object(cc, "record_turn_spend", side_effect=OSError("disk full")):
            ni._record_run_spend(_spent())


class TestDailyCeiling:
    def test_no_ceiling_never_refuses(self) -> None:
        cc.record_turn_spend(_spent(50_000_000), cwd=Path.cwd())

        assert ni._daily_ceiling_refusal(Console(quiet=True), quiet=True) is False

    def test_a_run_is_refused_once_todays_spend_reached_the_ceiling(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv(_env_vars.DAILY_CEILING_USD, "1.50")
        cc.record_turn_spend(_spent(), cwd=Path.cwd())

        refused = ni._daily_ceiling_refusal(Console(width=200), quiet=True)

        assert refused is True
        assert "cost.daily_ceiling_usd" in capsys.readouterr().out

    def test_a_run_under_the_ceiling_starts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(_env_vars.DAILY_CEILING_USD, "100")
        cc.record_turn_spend(_spent(), cwd=Path.cwd())

        assert ni._daily_ceiling_refusal(Console(quiet=True), quiet=False) is False

    def test_an_unreadable_gate_lets_the_run_start(self) -> None:
        with patch.object(cc, "daily_gate", side_effect=RuntimeError("boom")):
            assert ni._daily_ceiling_refusal(Console(quiet=True), quiet=True) is False

    async def test_a_refused_run_exits_2_before_any_model_is_built(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(_env_vars.DAILY_CEILING_USD, "1.50")
        cc.record_turn_spend(_spent(), cwd=Path.cwd())

        with patch("bog_agents_cli.non_interactive.create_model") as create_model:
            code = await ni.run_non_interactive("do the thing", quiet=True)

        assert code == 2
        create_model.assert_not_called()

    async def test_two_runs_in_a_row_stop_at_the_ceiling(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(_env_vars.DAILY_CEILING_USD, "3")

        async def stream(_agent, _input, _config, state, *_rest) -> None:
            state.stats.record_request("claude-sonnet-5-6", 1_000_000, 0)

        console = Console(quiet=True)
        assert ni._daily_ceiling_refusal(console, quiet=True) is False
        await _run_loop(stream)
        assert ni._daily_ceiling_refusal(console, quiet=True) is False
        await _run_loop(stream)
        assert ni._daily_ceiling_refusal(console, quiet=True) is True
