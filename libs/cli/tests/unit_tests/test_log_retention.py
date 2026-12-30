"""Retention for per-session server logs and crash dumps."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

from bog_agents_cli.log_retention import (
    CRASH_DUMP_KEEP,
    SERVER_LOG_KEEP,
    FileEntry,
    plan_retention,
    server_log_port,
    sweep,
    sweep_crash_dumps,
    sweep_server_logs,
)

if TYPE_CHECKING:
    import pytest

DAY = 86_400.0
NOW = 1_000 * DAY


def _entry(name: str, *, age_days: float, size: int = 100) -> FileEntry:
    return FileEntry(path=Path(name), size=size, mtime=NOW - age_days * DAY)


def _names(entries: list[FileEntry]) -> list[str]:
    return [entry.path.name for entry in entries]


class TestPlan:
    def test_keeps_the_newest_n(self) -> None:
        entries = [_entry(f"f{i}", age_days=i) for i in range(6)]

        assert _names(plan_retention(entries, keep=4, now=NOW)) == ["f5", "f4"]

    def test_drops_files_past_the_age_limit(self) -> None:
        entries = [
            _entry("new", age_days=1),
            _entry("old", age_days=20),
            _entry("older", age_days=40),
        ]

        assert _names(plan_retention(entries, keep=10, max_age_days=14, now=NOW)) == [
            "older",
            "old",
        ]

    def test_enforces_the_total_size_cap(self) -> None:
        entries = [
            _entry("a", age_days=1, size=40),
            _entry("b", age_days=2, size=40),
            _entry("c", age_days=3, size=40),
        ]

        assert _names(
            plan_retention(entries, keep=10, max_total_bytes=90, now=NOW)
        ) == ["c"]

    def test_a_small_older_file_can_stay_when_a_big_one_between_does_not_fit(
        self,
    ) -> None:
        entries = [
            _entry("a", age_days=1, size=40),
            _entry("huge", age_days=2, size=500),
            _entry("small", age_days=3, size=10),
        ]

        assert _names(
            plan_retention(entries, keep=10, max_total_bytes=90, now=NOW)
        ) == ["huge"]

    def test_the_newest_file_always_survives(self) -> None:
        entries = [_entry("only", age_days=400, size=10**9)]

        assert (
            plan_retention(entries, keep=0, max_total_bytes=1, max_age_days=1, now=NOW)
            == []
        )

    def test_nothing_to_do_on_an_empty_directory(self) -> None:
        assert plan_retention([], keep=3, now=NOW) == []


def _touch(path: Path, *, age_days: float, size: int = 10) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    stamp = NOW - age_days * DAY
    os.utime(path, (stamp, stamp))
    return path


class TestSweep:
    def test_removes_only_files_matching_the_pattern(self, tmp_path: Path) -> None:
        for i in range(5):
            _touch(tmp_path / f"server-{5000 + i}.log", age_days=i)
        other = _touch(tmp_path / "notes.txt", age_days=900)

        result = sweep(tmp_path, "server-*.log", keep=2, now=NOW)

        assert sorted(p.name for p in tmp_path.glob("server-*.log")) == [
            "server-5000.log",
            "server-5001.log",
        ]
        assert other.exists()
        assert len(result.removed) == 3
        assert result.freed_bytes == 30

    def test_a_file_in_use_is_left_alone(self, tmp_path: Path) -> None:
        for i in range(4):
            _touch(tmp_path / f"server-{6000 + i}.log", age_days=i)

        result = sweep(
            tmp_path,
            "server-*.log",
            keep=1,
            in_use=lambda path: path.name == "server-6003.log",
            now=NOW,
        )

        assert (tmp_path / "server-6003.log").exists()
        assert [p.name for p in result.skipped] == ["server-6003.log"]
        assert len(result.removed) == 2

    def test_an_in_use_check_that_raises_counts_as_in_use(self, tmp_path: Path) -> None:
        for i in range(3):
            _touch(tmp_path / f"server-{6100 + i}.log", age_days=i)

        def _boom(_path: Path) -> bool:
            msg = "probe failed"
            raise OSError(msg)

        result = sweep(tmp_path, "server-*.log", keep=1, in_use=_boom, now=NOW)

        assert result.removed == ()
        assert len(list(tmp_path.glob("server-*.log"))) == 3

    def test_protected_paths_survive(self, tmp_path: Path) -> None:
        old = _touch(tmp_path / "server-7000.log", age_days=300)
        _touch(tmp_path / "server-7001.log", age_days=1)

        sweep(
            tmp_path, "server-*.log", keep=1, max_age_days=14, protect=(old,), now=NOW
        )

        assert old.exists()

    def test_a_missing_directory_is_a_no_op(self, tmp_path: Path) -> None:
        result = sweep(tmp_path / "absent", "*.log", keep=1)

        assert result.removed == ()
        assert result.freed_bytes == 0


class TestServerLogs:
    def test_port_is_read_from_the_file_name(self) -> None:
        assert server_log_port(Path("server-61405.log")) == 61405
        assert server_log_port(Path("server-abc.log")) is None
        assert server_log_port(Path("other.log")) is None

    def test_old_session_logs_go_and_a_live_servers_log_stays(
        self, tmp_path: Path
    ) -> None:
        import time

        now = time.time()
        for i in range(SERVER_LOG_KEEP + 6):
            path = tmp_path / f"server-{8000 + i}.log"
            path.write_bytes(b"x" * 10)
            os.utime(path, (now - i * 60, now - i * 60))
        live_port = 8000 + SERVER_LOG_KEEP + 5  # the oldest file, still being written

        result = sweep_server_logs(tmp_path, port_in_use=lambda port: port == live_port)

        remaining = sorted(p.name for p in tmp_path.glob("server-*.log"))
        assert f"server-{live_port}.log" in remaining
        assert len(remaining) == SERVER_LOG_KEEP + 1
        assert len(result.removed) == 5

    def test_starting_a_server_sweeps_the_log_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import time

        from bog_agents_cli import server

        now = time.time()
        for i in range(SERVER_LOG_KEEP + 4):
            path = tmp_path / f"server-{9000 + i}.log"
            path.write_bytes(b"x")
            os.utime(path, (now - (i + 1) * 60, now - (i + 1) * 60))
        new_log = tmp_path / "server-9999.log"

        monkeypatch.setattr(server, "_port_in_use", lambda _host, _port: False)
        server._sweep_old_server_logs(new_log, "127.0.0.1")

        assert len(list(tmp_path.glob("server-*.log"))) == SERVER_LOG_KEEP


class TestCrashDumps:
    def test_keeps_the_newest_dumps(self, tmp_path: Path) -> None:
        import time

        now = time.time()
        for i in range(CRASH_DUMP_KEEP + 7):
            path = tmp_path / f"2026010{i % 10}T0000{i:02d}Z.log"
            path.write_bytes(b"dump")
            os.utime(path, (now - i * 60, now - i * 60))

        result = sweep_crash_dumps(tmp_path)

        assert len(list(tmp_path.glob("*.log"))) == CRASH_DUMP_KEEP
        assert len(result.removed) == 7

    def test_writing_a_dump_trims_the_directory(self, tmp_path: Path) -> None:
        import time

        from bog_agents_cli._panic import write_panic_dump

        crash = tmp_path / "crash"
        crash.mkdir()
        now = time.time()
        for i in range(CRASH_DUMP_KEEP + 5):
            path = crash / f"old-{i:02d}.log"
            path.write_bytes(b"dump")
            os.utime(path, (now - 3600 - i * 60, now - 3600 - i * 60))

        try:
            msg = "boom"
            raise RuntimeError(msg)
        except RuntimeError as e:
            written = write_panic_dump(e, config_dir=tmp_path)

        assert written is not None
        assert written.exists()
        assert len(list(crash.glob("*.log"))) == CRASH_DUMP_KEEP
