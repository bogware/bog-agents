"""Whether a pid names a live process: answered without starting another process."""

from __future__ import annotations

import os
import subprocess
import sys
import time

import pytest

from bog_agents_cli import _proc


def _exited_pid() -> int:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait(timeout=60)
    return child.pid


def test_this_process_is_running() -> None:
    assert _proc.is_running(os.getpid()) is True


def test_a_live_child_is_running_and_an_exited_one_is_not() -> None:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        assert _proc.is_running(child.pid) is True
    finally:
        child.kill()
        child.wait(timeout=60)

    assert _proc.is_running(child.pid) is False
    assert _proc.is_running(_exited_pid()) is False


@pytest.mark.parametrize("pid", [0, -1, -4321])
def test_a_pid_that_cannot_exist_is_not_running(pid: int) -> None:
    assert _proc.is_running(pid) is False


def test_asking_does_not_start_a_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """The check runs on every agent build; `tasklist` cost about 200 ms each time."""
    started: list[object] = []

    def _refuse(*args: object, **kwargs: object) -> None:
        started.append(args)
        msg = "no process may be started to answer this"
        raise AssertionError(msg)

    monkeypatch.setattr(subprocess, "run", _refuse)
    monkeypatch.setattr(subprocess, "Popen", _refuse)

    assert _proc.is_running(os.getpid()) is True
    assert started == []


def test_asking_is_quick() -> None:
    started = time.perf_counter()
    for _ in range(20):
        _proc.is_running(os.getpid())

    assert time.perf_counter() - started < 1.0  # 20 `tasklist` calls took about 4 s


@pytest.mark.skipif(
    sys.platform != "win32", reason="the System process (pid 4) is a Windows fixture"
)
def test_a_process_this_user_may_not_open_still_counts_as_running() -> None:
    assert _proc.is_running(4) is True


def test_a_failing_lookup_means_not_running(monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.platform != "win32":
        pytest.skip("POSIX asks with signal 0 and has its own handlers")
    from bog_agents import session_registry

    def _boom(pid: int) -> bool:
        msg = "kernel32 unavailable"
        raise OSError(msg)

    monkeypatch.setattr(session_registry, "pid_alive", _boom)

    assert _proc.is_running(os.getpid()) is False
