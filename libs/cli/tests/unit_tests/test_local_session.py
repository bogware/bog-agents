"""Headless runs build the agent graph in-process instead of behind a server subprocess."""

from __future__ import annotations

import io
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, AIMessageChunk

from bog_agents_cli import _env_vars
from bog_agents_cli.config import ModelResult
from bog_agents_cli.local_session import in_process_enabled, local_session
from bog_agents_cli.non_interactive import run_non_interactive

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence
    from pathlib import Path


class _FakeModel(GenericFakeChatModel):
    """A scripted chat model that accepts tool binding."""

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> _FakeModel:
        return self


def _model(*replies: str) -> _FakeModel:
    return _FakeModel(messages=iter([AIMessage(content=reply) for reply in replies]))


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A git-rooted working directory, with headless runs on their default path."""
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(_env_vars.HEADLESS_IN_PROCESS, raising=False)
    monkeypatch.delenv(_env_vars.TOOL_GROUPS, raising=False)
    return tmp_path


class TestSwitch:
    def test_in_process_is_the_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(_env_vars.HEADLESS_IN_PROCESS, raising=False)

        assert in_process_enabled() is True

    @pytest.mark.parametrize(
        ("value", "expected"), [("0", False), ("false", False), ("1", True)]
    )
    def test_env_var_selects_the_path(
        self, monkeypatch: pytest.MonkeyPatch, value: str, expected: bool
    ) -> None:
        monkeypatch.setenv(_env_vars.HEADLESS_IN_PROCESS, value)

        assert in_process_enabled() is expected


class TestLocalSession:
    async def test_yields_a_graph_that_streams_pregel_tuples_and_persists_the_thread(
        self, project: Path
    ) -> None:
        from bog_agents_cli.sessions import get_checkpointer

        config = {"configurable": {"thread_id": "local-thread-1"}}
        chunks: list[Any] = []

        async with local_session(
            model=_model("hello from the graph"),
            assistant_id="agent",
            auto_approve=True,
            no_mcp=True,
        ) as (agent, server):
            assert server is None
            async for chunk in agent.astream(
                {"messages": [{"role": "user", "content": "hi"}]},
                stream_mode=["messages", "updates"],
                subgraphs=True,
                config=config,
                durability="exit",
            ):
                chunks.append(chunk)

        assert chunks
        assert all(isinstance(chunk, tuple) and len(chunk) == 3 for chunk in chunks)
        assert {mode for _ns, mode, _data in chunks} <= {"messages", "updates"}
        text = "".join(
            data[0].content
            for _ns, mode, data in chunks
            if mode == "messages"
            and isinstance(data[0], AIMessageChunk)
            and isinstance(data[0].content, str)
        )
        assert "hello from the graph" in text

        # Same sessions.db the TUI and `-r` read: the thread is there after the run.
        async with get_checkpointer() as saver:
            saved = await saver.aget_tuple(config)  # type: ignore[arg-type]
        assert saved is not None
        assert any(
            "hello from the graph" in str(getattr(m, "content", ""))
            for m in saved.checkpoint["channel_values"]["messages"]
        )

    async def test_a_missing_explicit_mcp_config_is_an_error(
        self, project: Path
    ) -> None:
        with pytest.raises(FileNotFoundError):
            async with local_session(
                model=_model("x"),
                assistant_id="agent",
                mcp_config_path=str(project / "nope.json"),
            ):
                pass


class TestHeadlessRun:
    """`run_non_interactive` end to end: real graph, real stream loop, scripted model."""

    @staticmethod
    async def _run(
        model: _FakeModel, capsys: pytest.CaptureFixture[str], **kwargs: Any
    ) -> tuple[int, str]:
        with (
            patch(
                "bog_agents_cli.non_interactive.create_model",
                return_value=ModelResult(
                    model=model, model_name="scripted", provider="test"
                ),
            ),
            patch(
                "bog_agents_cli.server_manager.start_server_and_get_agent",
                new_callable=AsyncMock,
            ) as start_server,
        ):
            code = await run_non_interactive(
                message="say the word", quiet=True, no_mcp=True, **kwargs
            )
        start_server.assert_not_called()
        return code, capsys.readouterr().out

    async def test_a_one_shot_run_answers_without_starting_a_server(
        self, project: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out = await self._run(_model("pong"), capsys)

        assert code == 0
        assert "pong" in out

    async def test_a_resumed_thread_carries_its_history(
        self, project: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from bog_agents_cli.sessions import get_checkpointer

        code, _ = await self._run(
            _model("first answer"), capsys, resume_thread_id="resume-me"
        )
        assert code == 0
        code, out = await self._run(
            _model("second answer"), capsys, resume_thread_id="resume-me"
        )
        assert code == 0
        assert "second answer" in out

        async with get_checkpointer() as saver:
            saved = await saver.aget_tuple({"configurable": {"thread_id": "resume-me"}})
        assert saved is not None
        contents = [
            str(getattr(m, "content", ""))
            for m in saved.checkpoint["channel_values"]["messages"]
        ]
        assert any("first answer" in c for c in contents)
        assert any("second answer" in c for c in contents)


class TestPathSelection:
    @staticmethod
    async def _run_with_fake_sessions(
        **run_kwargs: Any,
    ) -> tuple[dict[str, Any] | None, MagicMock, Any]:
        seen: dict[str, Any] = {}
        agent = MagicMock()

        async def _empty() -> AsyncIterator[Any]:
            return
            yield  # pragma: no cover - makes this an async generator

        agent.astream = MagicMock(return_value=_empty())

        @asynccontextmanager
        async def _fake_local(**kwargs: Any) -> AsyncGenerator[tuple[Any, None], None]:
            seen.update(kwargs)
            yield agent, None

        model = MagicMock()
        with (
            patch(
                "bog_agents_cli.non_interactive.create_model",
                return_value=ModelResult(model=model, model_name="m", provider="test"),
            ),
            patch("bog_agents_cli.non_interactive.settings") as settings,
            patch(
                "bog_agents_cli.non_interactive.build_langsmith_thread_url",
                return_value=None,
            ),
            patch("bog_agents_cli.local_session.local_session", _fake_local),
            patch(
                "bog_agents_cli.server_manager.start_server_and_get_agent",
                new_callable=AsyncMock,
                return_value=(agent, MagicMock(), None),
            ) as start_server,
        ):
            settings.shell_allow_list = None
            settings.has_tavily = False
            settings.model_name = None
            await run_non_interactive(message="task", quiet=True, **run_kwargs)
        return (seen or None), start_server, model

    async def test_default_builds_in_process_with_the_model_already_created(
        self, project: Path
    ) -> None:
        local_kwargs, start_server, model = await self._run_with_fake_sessions()

        start_server.assert_not_called()
        assert local_kwargs is not None
        assert local_kwargs["model"] is model
        assert local_kwargs["interactive"] is False
        assert local_kwargs["harness_profile"] is None
        assert local_kwargs["restricted"] is False

    async def test_flags_reach_the_in_process_session(self, project: Path) -> None:
        local_kwargs, _start, _model_obj = await self._run_with_fake_sessions(
            mini=True,
            restricted=True,
            auto_approve=True,
            sandbox_type="modal",
            plan_only=True,
            no_mcp=True,
        )

        assert local_kwargs is not None
        assert local_kwargs["harness_profile"] == "lean"
        assert local_kwargs["restricted"] is True
        assert (
            local_kwargs["enable_shell"] is False
        )  # restricted wins over --auto-approve
        assert local_kwargs["sandbox_type"] == "modal"
        assert local_kwargs["plan_only"] is True
        assert local_kwargs["no_mcp"] is True

    async def test_switching_it_off_goes_back_through_the_server(
        self, project: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(_env_vars.HEADLESS_IN_PROCESS, "0")

        local_kwargs, start_server, _model_obj = await self._run_with_fake_sessions()

        assert local_kwargs is None
        start_server.assert_called_once()


def test_importing_the_headless_path_does_not_load_the_anthropic_sdk() -> None:
    """A fresh interpreter: an Ollama or OpenAI one-shot must not pay for the Anthropic SDK import."""
    import subprocess

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys\n"
            "import bog_agents_cli.non_interactive, bog_agents_cli.local_session, bog_agents_cli.agent\n"
            "print('LOADED', sorted(m for m in ('anthropic', 'langchain_anthropic') if m in sys.modules))\n",
        ],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "LOADED []" in result.stdout, io.StringIO(result.stdout).read()


def test_importing_the_headless_path_does_not_load_textual() -> None:
    """A fresh interpreter: `-p` / `-n` never draw a TUI, so they must not pay for importing one."""
    import subprocess

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys\n"
            "import bog_agents_cli.non_interactive, bog_agents_cli.local_session, bog_agents_cli.agent\n"
            "print('LOADED', sorted(m for m in ('textual', 'bog_agents_cli.textual_adapter') if m in sys.modules))\n",
        ],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "LOADED []" in result.stdout, io.StringIO(result.stdout).read()


def test_the_adapter_still_offers_the_names_that_moved_out_of_it() -> None:
    """`textual_adapter` was their home; imports and patches written against it keep working."""
    from bog_agents_cli import git_branch, session_stats, textual_adapter

    for name in (
        "ModelStats",
        "SessionStats",
        "format_token_count",
        "print_usage_table",
    ):
        assert getattr(textual_adapter, name) is getattr(session_stats, name)
    for name in (
        "_get_git_branch",
        "_invalidate_git_branch_cache",
        "_git_branch_cache",
    ):
        assert getattr(textual_adapter, name) is getattr(git_branch, name)
