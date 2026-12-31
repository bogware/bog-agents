"""Compaction and pruning of the sessions database."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from bog_agents_cli import session_retention as sr
from bog_agents_cli.session_retention import CheckpointRef, checkpoints_to_keep

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence
    from pathlib import Path

NOW = 1_800_000_000.0
DAY = 86_400.0


def _refs(*sources: str | None) -> list[CheckpointRef]:
    return [
        CheckpointRef(f"c{index:03d}", source) for index, source in enumerate(sources)
    ]


class TestKeepRule:
    def test_an_empty_thread_keeps_nothing(self) -> None:
        assert checkpoints_to_keep([]) == set()

    def test_one_turn_keeps_its_start_and_its_end(self) -> None:
        refs = _refs("input", "loop", "loop", "loop")

        assert checkpoints_to_keep(refs) == {"c000", "c003"}

    def test_each_turn_keeps_its_start_and_its_end(self) -> None:
        #             turn 1                 turn 2                 turn 3
        refs = _refs(
            "input", "loop", "loop", "input", "loop", "loop", "loop", "input", "loop"
        )

        assert checkpoints_to_keep(refs) == {
            "c000",
            "c002",
            "c003",
            "c006",
            "c007",
            "c008",
        }

    def test_updates_and_forks_are_kept(self) -> None:
        refs = _refs("input", "loop", "update", "loop", "fork", "loop")

        assert {"c002", "c004"} <= checkpoints_to_keep(refs)

    def test_a_thread_with_no_recorded_sources_keeps_first_and_last(self) -> None:
        refs = _refs("loop", "loop", "loop", "loop")

        assert checkpoints_to_keep(refs) == {"c000", "c003"}

    def test_compacting_twice_keeps_the_same_rows(self) -> None:
        refs = _refs(
            "input",
            "loop",
            "loop",
            "input",
            "loop",
            "loop",
            "input",
            "loop",
            "loop",
            "loop",
        )
        once = checkpoints_to_keep(refs)
        survivors = [ref for ref in refs if ref.checkpoint_id in once]

        assert checkpoints_to_keep(survivors) == once


def _stamp(seconds_ago: float) -> str:
    return datetime.fromtimestamp(NOW - seconds_ago, tz=UTC).isoformat()


class _Db:
    """A sessions database with the checkpointer's schema, filled by hand."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._next = 0
        self._conn = sqlite3.connect(path, isolation_level=None)
        self._conn.execute(
            "PRAGMA synchronous = OFF"
        )  # a test fixture: skip the fsync per insert
        self._conn.executescript(
            """
            CREATE TABLE checkpoints (
                thread_id TEXT NOT NULL, checkpoint_ns TEXT NOT NULL DEFAULT '', checkpoint_id TEXT NOT NULL,
                parent_checkpoint_id TEXT, type TEXT, checkpoint BLOB, metadata BLOB,
                PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id));
            CREATE TABLE writes (
                thread_id TEXT NOT NULL, checkpoint_ns TEXT NOT NULL DEFAULT '', checkpoint_id TEXT NOT NULL,
                task_id TEXT NOT NULL, idx INTEGER NOT NULL, channel TEXT NOT NULL, type TEXT, value BLOB,
                PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx));
            CREATE TABLE thread_metadata (thread_id TEXT PRIMARY KEY, label TEXT);
            """
        )

    def close(self) -> None:
        self._conn.close()

    def add(
        self,
        thread: str,
        source: str,
        *,
        seconds_ago: float,
        namespace: str = "",
        writes: int = 1,
        size: int = 2000,
    ) -> str:
        self._next += 1
        checkpoint_id = f"{self._next:08d}"
        metadata = json.dumps({"source": source, "updated_at": _stamp(seconds_ago)})
        self._conn.execute(
            "INSERT INTO checkpoints VALUES (?, ?, ?, NULL, 'msgpack', ?, ?)",
            (thread, namespace, checkpoint_id, b"s" * size, metadata),
        )
        for index in range(writes):
            self._conn.execute(
                "INSERT INTO writes VALUES (?, ?, ?, 'task', ?, 'messages', 'msgpack', ?)",
                (thread, namespace, checkpoint_id, index, b"w" * 100),
            )
        return checkpoint_id

    def turn(self, thread: str, *, steps: int, seconds_ago: float) -> tuple[str, str]:
        """Add one turn; returns `(start id, end id)`."""
        start = self.add(thread, "input", seconds_ago=seconds_ago)
        end = start
        for _ in range(steps):
            end = self.add(thread, "loop", seconds_ago=seconds_ago)
        return start, end

    def ids(self, thread: str, namespace: str = "") -> list[str]:
        with sqlite3.connect(self.path) as conn:
            return [
                row[0]
                for row in conn.execute(
                    "SELECT checkpoint_id FROM checkpoints WHERE thread_id = ? AND checkpoint_ns = ? ORDER BY checkpoint_id",
                    (thread, namespace),
                )
            ]

    def write_owners(self, thread: str) -> set[str]:
        with sqlite3.connect(self.path) as conn:
            return {
                row[0]
                for row in conn.execute(
                    "SELECT DISTINCT checkpoint_id FROM writes WHERE thread_id = ?",
                    (thread,),
                )
            }

    def threads(self) -> set[str]:
        with sqlite3.connect(self.path) as conn:
            return {
                row[0]
                for row in conn.execute("SELECT DISTINCT thread_id FROM checkpoints")
            }


@pytest.fixture
def db(tmp_path: Path) -> Iterator[_Db]:
    database = _Db(tmp_path / "sessions.db")
    yield database
    database.close()


class TestCompact:
    def test_an_idle_thread_keeps_turn_boundaries_and_its_latest_state(
        self, db: _Db
    ) -> None:
        start1, end1 = db.turn("t", steps=6, seconds_ago=3 * DAY)
        start2, end2 = db.turn("t", steps=6, seconds_ago=2 * DAY)

        result = sr.compact(db.path, now=NOW)

        assert db.ids("t") == [start1, end1, start2, end2]
        assert result.checkpoints_removed == 10
        assert result.threads_compacted == 1
        assert db.write_owners("t") == {start1, end1, start2, end2}
        assert result.writes_removed == 10

    def test_a_recently_used_thread_is_left_alone(self, db: _Db) -> None:
        db.turn("busy", steps=5, seconds_ago=60)
        before = db.ids("busy")

        result = sr.compact(db.path, now=NOW)

        assert db.ids("busy") == before
        assert result.threads_skipped_active == 1
        assert result.checkpoints_removed == 0

    def test_zero_idle_window_compacts_everything(self, db: _Db) -> None:
        start, end = db.turn("busy", steps=5, seconds_ago=60)

        sr.compact(db.path, now=NOW, idle_seconds=0)

        assert db.ids("busy") == [start, end]

    def test_only_the_newest_checkpoint_survives_in_each_subgraph_namespace(
        self, db: _Db
    ) -> None:
        db.turn("t", steps=2, seconds_ago=DAY)
        for _ in range(4):
            db.add("t", "loop", seconds_ago=DAY, namespace="tools:abc")
        newest_abc = db.ids("t", "tools:abc")[-1]
        only_def = db.add("t", "loop", seconds_ago=DAY, namespace="tools:def")

        sr.compact(db.path, now=NOW)

        assert db.ids("t", "tools:abc") == [newest_abc]
        assert db.ids("t", "tools:def") == [only_def]

    def test_a_dry_run_counts_without_deleting(self, db: _Db) -> None:
        db.turn("t", steps=6, seconds_ago=DAY)
        before = db.ids("t")

        result = sr.compact(db.path, now=NOW, dry_run=True)

        assert db.ids("t") == before
        assert result.dry_run is True
        assert result.checkpoints_removed == 5
        assert result.writes_removed == 5

    def test_a_second_pass_removes_nothing(self, db: _Db) -> None:
        for age in (5, 4, 3):
            db.turn("t", steps=6, seconds_ago=age * DAY)
        sr.compact(db.path, now=NOW)
        kept = db.ids("t")

        again = sr.compact(db.path, now=NOW)

        assert again.checkpoints_removed == 0
        assert db.ids("t") == kept

    def test_threads_can_be_selected(self, db: _Db) -> None:
        db.turn("a", steps=4, seconds_ago=DAY)
        db.turn("b", steps=4, seconds_ago=DAY)
        b_before = db.ids("b")

        result = sr.compact(db.path, now=NOW, thread_ids=["a"])

        assert len(db.ids("a")) == 2
        assert db.ids("b") == b_before
        assert result.threads_seen == 1

    def test_vacuum_returns_the_space(self, db: _Db) -> None:
        for _ in range(20):
            db.turn("t", steps=10, seconds_ago=DAY)
        size_before = db.path.stat().st_size

        result = sr.compact(db.path, now=NOW)

        assert result.vacuumed is True
        assert result.bytes_after < size_before
        assert result.bytes_freed > 0

    def test_a_missing_database_is_a_no_op(self, tmp_path: Path) -> None:
        result = sr.compact(tmp_path / "absent.db", now=NOW)

        assert result.checkpoints_removed == 0
        assert not (tmp_path / "absent.db").exists()


class TestPrune:
    def test_deletes_threads_older_than_the_limit(self, db: _Db) -> None:
        db.turn("old", steps=2, seconds_ago=100 * DAY)
        db.turn("new", steps=2, seconds_ago=1 * DAY)
        with sqlite3.connect(db.path) as conn:
            conn.execute("INSERT INTO thread_metadata VALUES ('old', 'label')")

        result = sr.prune(db.path, older_than_days=30, now=NOW)

        assert result.thread_ids == ["old"]
        assert db.threads() == {"new"}
        assert db.write_owners("old") == set()
        with sqlite3.connect(db.path) as conn:
            assert (
                conn.execute("SELECT COUNT(*) FROM thread_metadata").fetchone()[0] == 0
            )

    def test_keeps_the_most_recent_n(self, db: _Db) -> None:
        for index in range(5):
            db.turn(f"t{index}", steps=1, seconds_ago=(index + 1) * DAY)

        result = sr.prune(db.path, keep=2, now=NOW)

        assert db.threads() == {"t0", "t1"}
        assert sorted(result.thread_ids) == ["t2", "t3", "t4"]

    def test_a_dry_run_deletes_nothing(self, db: _Db) -> None:
        db.turn("old", steps=2, seconds_ago=100 * DAY)

        result = sr.prune(db.path, older_than_days=30, now=NOW, dry_run=True)

        assert result.thread_ids == ["old"]
        assert db.threads() == {"old"}

    def test_a_thread_without_a_timestamp_is_never_deleted_by_age(
        self, db: _Db
    ) -> None:
        with sqlite3.connect(db.path) as conn:
            conn.execute(
                "INSERT INTO checkpoints VALUES ('mystery', '', '1', NULL, 'msgpack', x'00', '{}')"
            )

        result = sr.prune(db.path, older_than_days=1, now=NOW)

        assert result.thread_ids == []
        assert db.threads() == {"mystery"}

    @pytest.mark.parametrize("kwargs", [{}, {"older_than_days": -1}, {"keep": -1}])
    def test_bad_arguments_are_refused(self, db: _Db, kwargs: dict[str, float]) -> None:
        with pytest.raises(ValueError, match=r"prune|negative"):
            sr.prune(db.path, **kwargs)  # type: ignore[arg-type]


class TestCommand:
    def test_usage_reports_the_database_size(self, db: _Db) -> None:
        db.turn("t", steps=6, seconds_ago=DAY)

        ok, text = sr.run_maintenance("usage", db_path=db.path)

        assert ok is True
        assert "1 threads" in text
        assert "7 checkpoints" in text
        assert "compact --dry-run" in text

    def test_compact_reports_what_it_removed(self, db: _Db) -> None:
        db.turn("t", steps=6, seconds_ago=30 * DAY)

        ok, text = sr.run_maintenance("compact", ["--all"], db_path=db.path)

        assert ok is True
        assert "Removed 5 mid-turn checkpoints" in text
        assert "still resumes" in text
        assert len(db.ids("t")) == 2

    def test_compact_dry_run_changes_nothing(self, db: _Db) -> None:
        db.turn("t", steps=6, seconds_ago=30 * DAY)

        ok, text = sr.run_maintenance(
            "compact", ["--dry-run", "--all"], db_path=db.path
        )

        assert ok is True
        assert text.startswith("Would remove 5")
        assert len(db.ids("t")) == 7

    def test_prune_needs_a_criterion(self, db: _Db) -> None:
        db.turn("t", steps=1, seconds_ago=400 * DAY)

        ok, text = sr.run_maintenance("prune", db_path=db.path)

        assert ok is False
        assert "--older-than" in text
        assert db.threads() == {"t"}

    @pytest.mark.parametrize(
        "args",
        [
            ["--older-than", "30"],
            ["--older-than=30d"],
            ["--older-than", "30", "--keep", "5"],
        ],
    )
    def test_prune_accepts_its_flags(self, db: _Db, args: list[str]) -> None:
        db.turn("old", steps=1, seconds_ago=400 * DAY)
        db.turn("new", steps=1, seconds_ago=DAY)

        ok, text = sr.run_maintenance("prune", args, db_path=db.path)

        assert ok is True
        assert "Deleted 1 threads" in text
        assert db.threads() == {"new"}

    @pytest.mark.parametrize(
        ("verb", "args"),
        [
            ("prune", ["--older-than", "soon"]),
            ("prune", ["--keep"]),
            ("compact", ["--everything"]),
            ("nope", []),
        ],
    )
    def test_bad_input_is_a_usage_error_and_deletes_nothing(
        self, db: _Db, verb: str, args: list[str]
    ) -> None:
        db.turn("t", steps=3, seconds_ago=400 * DAY)
        before = db.ids("t")

        ok, text = sr.run_maintenance(verb, args, db_path=db.path)

        assert ok is False
        assert "Usage" in text
        assert db.ids("t") == before

    def test_the_slash_command_line_is_parsed(
        self, db: _Db, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db.turn("t", steps=6, seconds_ago=30 * DAY)
        monkeypatch.setattr(sr, "default_db_path", lambda: db.path)

        text = sr.run_maintenance_command("/threads compact --all")

        assert "Removed 5 mid-turn checkpoints" in text
        assert sr.run_maintenance_command("/threads").startswith("Usage")


class TestAutoCompact:
    @staticmethod
    def _wait_for_the_pass() -> None:
        import threading

        for thread in threading.enumerate():
            if thread.name == "bog-agents-session-compact":
                thread.join(timeout=30)

    def test_on_by_default(self, db: _Db, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("BOG_AGENTS_SESSIONS_AUTO_COMPACT", raising=False)
        db.turn("t", steps=6, seconds_ago=30 * DAY)

        assert sr.start_auto_compact(db_path=db.path) is True
        self._wait_for_the_pass()

        assert len(db.ids("t")) == 2

    @pytest.mark.parametrize("value", ["0", "false"])
    def test_turning_it_off_keeps_every_step(
        self, db: _Db, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        monkeypatch.setenv("BOG_AGENTS_SESSIONS_AUTO_COMPACT", value)
        db.turn("t", steps=6, seconds_ago=30 * DAY)
        before = db.ids("t")

        assert sr.start_auto_compact(db_path=db.path) is False
        assert db.ids("t") == before

    def test_a_thread_used_in_the_last_hour_is_left_alone(
        self, db: _Db, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("BOG_AGENTS_SESSIONS_AUTO_COMPACT", raising=False)
        db.turn("t", steps=6, seconds_ago=60)
        before = db.ids("t")

        assert sr.start_auto_compact(db_path=db.path) is True
        self._wait_for_the_pass()

        assert db.ids("t") == before

    def test_an_unreadable_option_means_off(
        self, db: _Db, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bog_agents_cli import config_manifest

        def _broken(_key: str) -> bool:
            msg = "config unreadable"
            raise RuntimeError(msg)

        monkeypatch.setattr(config_manifest, "resolve_option", _broken)
        db.turn("t", steps=6, seconds_ago=30 * DAY)

        assert sr.start_auto_compact(db_path=db.path) is False


class _ToolCallingModel(GenericFakeChatModel):
    """A scripted chat model that accepts tool binding."""

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> _ToolCallingModel:
        return self


class TestAgainstTheRealCheckpointer:
    """Threads written by the real graph, compacted, then resumed through the real graph."""

    @staticmethod
    async def _run_turn(thread_id: str, prompt: str, replies: list[AIMessage]) -> None:
        from bog_agents_cli.local_session import local_session

        model = _ToolCallingModel(messages=iter(replies))
        async with local_session(
            model=model, assistant_id="agent", auto_approve=True, no_mcp=True
        ) as (agent, _server):
            async for _chunk in agent.astream(
                {"messages": [{"role": "user", "content": prompt}]},
                stream_mode=["updates"],
                subgraphs=True,
                config={"configurable": {"thread_id": thread_id}},
            ):
                pass

    @staticmethod
    async def _messages(thread_id: str) -> list[str]:
        from bog_agents_cli.sessions import get_checkpointer

        async with get_checkpointer() as saver:
            saved = await saver.aget_tuple({"configurable": {"thread_id": thread_id}})
        assert saved is not None
        return [
            f"{type(m).__name__}:{m.content}"
            for m in saved.checkpoint["channel_values"]["messages"]
        ]

    # Three real sessions, each building the whole agent: a few seconds on a fast
    # disk and 29 s in a Linux container, against the suite's 30 s default.
    @pytest.mark.timeout(120)
    async def test_a_compacted_thread_resumes_with_its_whole_history(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bog_agents_cli.sessions import get_db_path

        (tmp_path / ".git").mkdir()
        (tmp_path / "notes.txt").write_text("remember the milk\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)

        def _read(call_id: str) -> AIMessage:
            call = {
                "name": "read_file",
                "args": {"file_path": str(tmp_path / "notes.txt")},
                "id": call_id,
                "type": "tool_call",
            }
            return AIMessage(content="", tool_calls=[call])

        await self._run_turn(
            "real",
            "first question",
            [_read("a1"), _read("a2"), _read("a3"), AIMessage(content="first answer")],
        )
        await self._run_turn(
            "real",
            "second question",
            [_read("b1"), _read("b2"), AIMessage(content="second answer")],
        )
        before = await self._messages("real")
        usage_before = sr.database_usage(get_db_path())

        result = sr.compact(get_db_path(), idle_seconds=0)

        usage_after = sr.database_usage(get_db_path())
        assert result.checkpoints_removed > 0
        assert usage_after.checkpoints < usage_before.checkpoints / 2
        assert await self._messages("real") == before

        # The thread keeps working: a third turn sees both earlier turns.
        await self._run_turn(
            "real", "third question", [AIMessage(content="third answer")]
        )
        after = await self._messages("real")
        assert after[: len(before)] == before
        assert after[-2:] == ["HumanMessage:third question", "AIMessage:third answer"]

        # And the thread listing still finds it, with its turn count intact.
        with sqlite3.connect(get_db_path()) as conn:
            turns = conn.execute(
                "SELECT COUNT(*) FROM checkpoints WHERE thread_id = 'real' AND checkpoint_ns = '' AND json_extract(metadata, '$.source') = 'input'"
            ).fetchone()[0]
        assert turns == 3
